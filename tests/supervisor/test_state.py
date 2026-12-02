import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from .case import SupervisorCase, WAIT, build_result, runner


class StateTests(SupervisorCase):
    def test_worker_secret_injection_matches_exact_task_or_owned_prefix_and_job_kind(self):
        secret, value = self.configure_worker_secrets()
        cfg = self.sup.cfg
        for task_id, owned, allowed in [('T1', ['src/'], True), ('T10', ['src/'], False),
                                         ('OTHER', ['data/import/real.py'], True), ('OTHER', ['metadata/import/'], False)]:
            task = {'id': task_id, 'owned_paths': owned}
            for kind in ('build', 'review'):
                with self.subTest(task=task, kind=kind):
                    env = runner.worker_secret_env(cfg.worker_secrets, cfg.secret_roots, task, kind)
                    self.assertEqual(env, {'SERVICE_API_KEY': value} if allowed and kind == 'build' else {})
        cfg.worker_secrets['SERVICE_API_KEY']['jobs'] = ['review']
        self.assertEqual(runner.worker_secret_env(cfg.worker_secrets, cfg.secret_roots, self.sup.task('T1'), 'review'),
                         {'SERVICE_API_KEY': value})
        self.assertEqual(runner.worker_secret_env(cfg.worker_secrets, cfg.secret_roots, self.sup.task('T1'), 'build'), {})
        secret.write_text('SERVICE_API_KEY=rotated-fixture-key\n')
        self.assertEqual(runner.worker_secret_env(cfg.worker_secrets, cfg.secret_roots, self.sup.task('T1'), 'review'),
                         {'SERVICE_API_KEY': 'rotated-fixture-key'})
        self.assertNotIn(value, runner.redact(value + ' rotated-fixture-key'))
        self.assertNotIn('rotated-fixture-key', runner.redact(value + ' rotated-fixture-key'))

    def test_worker_secret_stream_redaction_handles_split_values_escaping_and_utf8(self):
        secret, value = self.configure_worker_secrets()
        value = 'é-fixture-"quoted"-key'
        secret.write_text('SERVICE_API_KEY=' + value + '\n')
        runner.worker_secret_env(self.sup.cfg.worker_secrets, self.sup.cfg.secret_roots)
        output = self.root / 'captured.out'
        payload = ('é' * 40000 + value + '|' + json.dumps(value) + '|end').encode()
        with runner.captured_output(output) as out:
            for index in range(0, len(payload), 13):
                out.write(payload[index:index + 13])
        captured = output.read_text()
        self.assertEqual(captured, 'é' * 40000 + '[REDACTED]|"[REDACTED]"|end')
        self.assertNotIn(value, captured)
        first_read = threading.Event()
        select = runner.select.select
        cycles = []
        def selected(*args):
            cycles.append(True)
            if len(cycles) == 2:
                first_read.set()
            return select(*args)
        with patch.object(runner.select, 'select', side_effect=selected):
            with runner.captured_output(output) as out:
                inherited = os.dup(out.fileno())
                try:
                    encoded = value.encode()
                    out.write(encoded[:8])
                    self.assertTrue(first_read.wait(3))
                    out.write(encoded[8:])
                finally:
                    self.addCleanup(os.close, inherited)
        self.assertEqual(output.read_text(), '[REDACTED]')
        self.sup.event('T1', 'fixture ' + value)
        self.assertNotIn(value, (self.sup.state_dir / 'supervisor.log').read_text())

    def test_operator_cli_commands_preserve_evidence_and_record_events(self):
        self.sup.upd('T2', depends_on=[])
        evidence = dict(candidate_sha='a' * 40, approved_sha='a' * 40, build_worktree=str(self.work),
                        findings=[{'severity': 'major', 'detail': 'retained finding'}],
                        retained=[{'path': str(self.work), 'reason': 'keep'}], failures=[{'kind': 'checks'}])
        self.sup.upd('T1', state='approved', **evidence)
        for command, options, state, held in (
                ('hold', ['--reason', 'inspect candidate'], 'approved', 'inspect candidate'),
                ('release', [], 'approved', None),
                ('block', ['--reason', 'change direction'], 'blocked', None),
                ('supersede', ['--by', 'T2', '--reason', 'replacement scope'], 'superseded', None)):
            with self.subTest(command=command):
                self.assertEqual(runner.main(['--config', str(self.config), command, 'T1'] + options), 0)
                task = self.sup.task('T1')
                self.assertEqual((task['state'], task['hold_reason']), (state, held))
                for field, value in evidence.items():
                    self.assertEqual(task[field], value)
                event = self.sup.db.execute('SELECT task_id,message FROM events ORDER BY id DESC LIMIT 1').fetchone()
                self.assertEqual(event['task_id'], 'T1')
                self.assertIn('operator ' + command, event['message'])
                self.assertIn('evidence kept', event['message'])
        self.assertEqual(self.sup.task('T1')['superseded_by'], ['T2'])

    def test_status_can_open_a_current_database_during_an_operator_transaction(self):
        with self.sup.tx(immediate=True):
            self.sup.upd('T1', hold_reason='uncommitted hold')
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(['--config', str(self.config), 'status', '--json']), 0)
            self.assertEqual(json.loads(output.getvalue())['held'], [])

    def test_busy_operator_command_reports_a_clean_error_and_changes_nothing(self):
        connect = sqlite3.connect
        def impatient_connect(*args, **kwargs):
            kwargs['timeout'] = 0
            return connect(*args, **kwargs)
        before = list(self.sup.db.iterdump())
        with self.sup.tx(immediate=True), patch.object(runner.sqlite3, 'connect', side_effect=impatient_connect), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(runner.main(['--config', str(self.config), 'hold', 'T1', '--reason', 'inspect']), 2)
        self.assertIn('database is locked', error.getvalue())
        self.assertNotIn('Traceback', error.getvalue())
        self.assertEqual(list(self.sup.db.iterdump()), before)

    def test_operator_commands_fail_atomically_for_invalid_tasks_reasons_and_replacements(self):
        for command, tid, reason, by in (
                ('block', 'missing', 'reason', []), ('hold', 'T1', ' ', []),
                ('supersede', 'T1', 'reason', ['missing']), ('supersede', 'T1', 'reason', ['T1']),
                ('supersede', 'T1', 'reason', ['T2']), ('release', 'T1', None, [])):
            before = list(self.sup.db.iterdump())
            with self.subTest(command=command, tid=tid, by=by), self.assertRaises(runner.SupervisorError):
                self.sup.operator_task(command, tid, reason, by)
            self.assertEqual(list(self.sup.db.iterdump()), before)

    def test_partial_state_migrations_add_only_missing_states(self):
        for missing in ('superseded', 'integrating'):
            with self.subTest(missing=missing):
                legacy = runner.SCHEMA_SQL.replace(",'%s'" % missing, '')
                self.sup.db.execute('ALTER TABLE tasks RENAME TO saved_tasks')
                self.sup.db.executescript(legacy)
                self.sup.db.execute('INSERT INTO tasks SELECT * FROM saved_tasks')
                self.sup.db.execute('DROP TABLE saved_tasks')
                self.sup.db.commit()
                before = self.sup.tasks()
                self.sup.close()
                self.sup = runner.Supervisor(self.config).open_db()
                definition = self.sup.db.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
                for state in ('superseded', 'integrating'):
                    self.assertEqual(definition.count("'%s'" % state), 1)
                self.assertEqual(self.sup.tasks(), before)

    def test_network_outage_failures_retry_instead_of_blocking(self):
        detail = "git fetch --quiet origin failed (128): fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com"
        self.sup.upd('T1', failures=[], infra_failures=0, state='queued', question=None)
        for _ in range(self.sup.cfg.max_attempts * 2 + 1):
            self.sup.infra_failure(self.sup.task('T1'), 'prepare_build', detail)
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'queued')
        self.assertGreater(task['cooldown_until'], 0)
        self.assertFalse(self.sup.add_failure(task, 'integration', 'gh pr list failed: error connecting to api.github.com', counted=False))
        self.assertFalse(self.sup.add_failure(self.sup.task('T1'), 'integration', 'gh pr list failed: error connecting to api.github.com', counted=False))
        self.assertEqual(self.sup.task('T1')['state'], 'queued')

    def test_excluded_failure_kinds_never_trigger_identical_failure_rule(self):
        for kind in ('rate_limit', 'auth', 'guard_busy', 'timeout'):
            with self.subTest(kind=kind):
                self.sup.upd('T1', failures=[], state='queued')
                for _ in range(2):
                    self.assertFalse(self.sup.add_failure(self.sup.task('T1'), kind, 'same detail', counted=False))
                self.assertEqual(self.sup.task('T1')['state'], 'queued')

    def test_capacity_wait_does_not_consume_attempt_or_require_login(self):
        job, directory = self.job(outcome={'kind': 'rate_limit', 'error': 'capacity'})
        self.sup.reconcile_jobs()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertEqual(self.sup.task('T1')['attempt'], 0)
        self.assertGreater(self.sup.provider_row('codex')['cooldown_until'], runner.now())
        self.assertFalse(self.sup.provider_row('codex')['auth_blocked'])
        with patch.object(self.sup, 'launch_build') as launch:
            self.sup.dispatch()
            launch.assert_not_called()

    def test_lost_process_preserves_partial_work_for_bounded_repair(self):
        partial = self.work / 'partial.txt'
        partial.write_text('preserve this work')
        job, directory = self.job(state='running')
        self.sup.job_upd(job['id'], pid=111, proc_start='gone')
        runner.write_json(directory / 'launched.json', {'pid': 333, 'start': 'gone'})
        with patch.object(runner, 'proc_alive', return_value=False), patch.object(runner, 'processes_matching', return_value=[]):
            self.sup.reconcile_jobs()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertEqual(self.sup.task('T1')['attempt'], 1)
        self.assertEqual(partial.read_text(), 'preserve this work')

    def test_validate_tasks_reports_the_loader_rejections_without_writing(self):
        self.sup.upd('T1', state='building', attempt=1, base_sha='b' * 40)
        tasks = json.loads((self.root / 'tasks.json').read_text())
        tasks[0]['acceptance'] = ['A changed definition.']
        tasks += [{'id': 'T3', 'title': 'Protected', 'provider': 'claude', 'depends_on': [],
                   'owned_paths': ['tools/autopilot.py'], 'acceptance': ['x']},
                  {'id': 'T4', 'title': 'Unknown provider', 'provider': 'gemini', 'depends_on': ['MISSING'],
                   'owned_paths': ['../escape'], 'acceptance': ['x']},
                  {'id': 'T5', 'title': 'Cycle A', 'provider': 'codex', 'depends_on': ['T6'],
                   'owned_paths': ['a/'], 'acceptance': ['x']},
                  {'id': 'T6', 'title': 'Cycle B', 'provider': 'codex', 'depends_on': ['T5'],
                   'owned_paths': ['b/'], 'acceptance': ['x']},
                  {'id': 'T2', 'title': 'Duplicate', 'provider': 'codex', 'depends_on': [],
                   'owned_paths': ['c/'], 'acceptance': ['x']},
                  {'id': 'T7', 'title': 'Missing'},
                  'not a task']
        candidate = self.root / 'candidate.json'
        candidate.write_text(json.dumps(tasks))
        state = self.root / 'state'
        for live in (True, False):
            if not live:
                self.sup.close()
            before = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
            self.assertEqual(live, 'autopilot.sqlite3-shm' in before)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = runner.main(['--config', str(self.config), 'validate-tasks', str(candidate)])
            self.assertEqual(rc, 1)
            self.assertEqual({p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}, before)
        lines = out.getvalue().splitlines()
        errors = {line[len('ERROR task '):] for line in lines if line.startswith('ERROR task ')}
        self.assertIn('WARNING task T1: definition change ignored for started task: [\'acceptance\']', lines)
        self.assertEqual({e.split(':', 1)[0] for e in errors}, {'T2', 'T3', 'T4', 'T5', 'T6', 'T7', 'tasks[8]'})
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.cfg.tasks_file = candidate
        self.sup.reload_tasks()
        loaded = {message[len('BLOCKED: task '):].replace(' rejected: ', ': ', 1) for _, message in self.rejection_events()}
        self.assertEqual(loaded, errors)
        self.assertEqual(self.sup.task('T1')['acceptance'], ['A meaningful behavior works.'])
        valid = self.root / 'valid.json'
        valid.write_text(json.dumps(tasks[:2]))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(['--config', str(self.config), 'validate-tasks', str(valid)]), 0)

    def test_human_item_inside_a_single_criterion_does_not_count_as_deferring_the_criterion(self):
        self.sup.upd('T1', acceptance=['Browser screens for the labs, with a browser walkthrough meeting the polish bar M1-M13.'])
        task = self.convergent_review([], verdict='approve', human=[
            {'criterion': '1', 'item': "M12 frame rate 60 fps and input-to-paint latency on the operator's machine",
             'basis': 'hardware', 'reason': "Needs Riley's real hardware."}])
        self.assertEqual(task['state'], 'approved')
        self.sup.upd('T1', state='review_pending', approved_sha=None, punch_list=None, review_history=None, failures=[])
        self.sup.db.execute("DELETE FROM jobs")
        self.sup.db.commit()
        task = self.convergent_review([], verdict='approve', human=[
            {'criterion': '1', 'item': '', 'basis': 'hardware', 'reason': "Frame rate on the operator's Mac."}])
        self.assertEqual(task['failures'][-1]['kind'], 'invalid_review')

    def test_item_marked_with_perception_basis_is_accepted(self):
        self.sup.upd('T1', acceptance=['Lab screens for events and social reactions, with a browser walkthrough.'])
        task = self.convergent_review([], verdict='approve', human=[
            {'criterion': '1', 'item': "Riley's lab playtest: perceived event drama and authenticity of social reactions",
             'basis': 'perception', 'reason': 'Only Riley can judge the drama.'}])
        self.assertEqual(task['state'], 'approved')

    def test_more_than_ten_distinct_serious_findings_split_immediately(self):
        result = self.convergent_review([self.finding('Defect %d' % i) for i in range(11)])
        self.assertEqual(result['state'], 'superseded')
        self.assertEqual(result['review_history'][0]['total'], 11)
        self.assertIsNotNone(self.sup.task('SPLIT-T1'))

    def test_split_plan_over_the_path_limit_names_the_task_field_and_count(self):
        task = dict(self.sup.task('T1'), id='SPLIT-T1', split_plan={'origin': 'T1'})
        plan = {'tasks': [{'id': 'SPLIT-T1-01', 'title': 'First half of the work', 'provider': 'codex', 'depends_on': [],
                           'owned_paths': ['src/f%d.py' % i for i in range(13)], 'acceptance': ['Works']},
                          {'id': 'SPLIT-T1-02', 'title': 'Second half of the work', 'provider': 'codex', 'depends_on': [],
                           'owned_paths': ['lib/'], 'acceptance': ['Works']}]}
        with self.assertRaisesRegex(ValueError, r'SPLIT-T1-01 owned_paths must be 1 to 12 .*\(got 13\).*directory prefixes'):
            self.sup.validate_split(task, plan, [], [])

    def test_review_state_columns_migrate_without_resetting_existing_rows(self):
        for column in ('punch_list', 'review_history', 'split_plan', 'candidate_dependency', 'repair'):
            self.sup.db.execute('ALTER TABLE tasks DROP COLUMN ' + column)
        self.sup.db.commit()
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.assertEqual(self.sup.task('T1')['review_history'], [])
        self.assertEqual(len(self.sup.tasks()), 2)

    def test_existing_state_without_escalation_column_is_migrated(self):
        self.sup.db.execute('ALTER TABLE tasks DROP COLUMN escalation')
        self.sup.db.execute('ALTER TABLE jobs DROP COLUMN decision')
        self.sup.db.commit()
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        self.assertIsNone(self.sup.task('T1')['escalation'])
        self.assertIn('decision', {r[1] for r in self.sup.db.execute('PRAGMA table_info(jobs)').fetchall()})

    def test_done_task_clears_only_ignored_scratch_before_guard_finish(self):
        self.sup.cfg.scratch_dirs = ['.runtime', 'notes', '.linked', 'data', '.cache']
        build, build_outside = self.scratch_tree('unit-t1-b1')
        review, _ = self.scratch_tree('unit-t1-r2')
        finished = self.finish_merged(build, review)
        self.assertEqual(self.sup.task('T1')['state'], 'done')
        self.assertEqual(finished, [(str(build), False), (str(review), False)])
        for tree in (build, review):
            self.assertFalse((tree / '.runtime').exists())
            self.assertEqual((tree / 'data/private/save.json').read_text(), 'scratch\n')
            self.assertEqual((tree / 'notes/keep.md').read_text(), 'tracked\n')
            self.assertTrue((tree / '.linked').is_symlink())
            self.assertEqual((tree / '.cache/precious').read_text(), 'scratch\n')
        self.assertEqual((build_outside / 'precious').read_text(), 'keep\n')
        messages = [e['message'] for e in self.sup.db.execute("SELECT message FROM events WHERE task_id='T1'")]
        self.assertIn('scratch .runtime cleared from %s' % build, messages)
        self.assertIn('scratch notes kept in %s: not gitignored' % build, messages)
        self.assertIn('scratch .linked kept in %s: symlink' % build, messages)
        self.assertIn('scratch data kept in %s: not gitignored' % build, messages)
        self.assertIn('scratch .cache kept in %s: not gitignored' % build, messages)

    def test_recovery_tasks_refuse_declared_implementation_extensions(self):
        self.sup.cfg.allow_owned_overlap = True
        self.sup.cfg.ownership_mode = 'declared'
        git, base, job = self.candidate_repo()
        directory = Path(job['job_dir'])
        runner.write_json(directory / 'schema.json', runner.DECLARED_BUILD_SCHEMA)
        runner.write_json(directory / 'scope-extensions.json',
                          [{'path': 'src/value.py', 'reason': 'Implement the proposed recovery.'}])
        for purpose in ('diagnosis', 'decision'):
            with self.subTest(purpose=purpose):
                definition = runner.unblock.task_definition(self.sup, self.sup.task('T1'),
                                                             {'signature': 'a' * 16, 'class': 'diagnosis'}, purpose)
                tid = self.sup.queue_unblock(definition)
                self.sup.upd(tid, state='building', base_sha=base, build_worktree=str(self.work))
                task = self.sup.task(tid)
                with patch.object(self.sup, 'run_checks', return_value=(True, [])) as checks:
                    ok, kind, detail, _ = self.sup.validate_and_commit(task, directory, job['id'])
                self.assertEqual((ok, kind), (False, 'ownership'))
                self.assertIn('src/value.py: outside owned paths', detail)
                checks.assert_not_called()
                self.assertNotIn('DECLARED OWNERSHIP', self.sup.build_prompt(task))
                self.assertEqual(self.sup.task(tid)['owned_paths'], definition['owned_paths'])
                self.assertEqual(self.sup.task(tid)['scope_extensions'], [])
                self.assertEqual(git('rev-parse', 'HEAD'), base)
