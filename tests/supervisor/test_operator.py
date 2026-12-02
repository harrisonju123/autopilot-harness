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


class OperatorTests(SupervisorCase):
    def test_every_operator_command_records_an_intervention(self):
        self.sup.upd('T2', depends_on=[])
        question = 'Answer with: autopilot.py answer T1 "ANSWER"\nWorker question: Which storage format?'
        steps = (
            (['note', 'T1', 'Watching', 'the', 'merge', '--cause', 'other'], None,
             ('unit', 'T1', 'note', 'other', 'Watching the merge')),
            (['hold', 'T1', '--reason', 'inspect candidate'], None, ('unit', 'T1', 'hold', 'other', 'inspect candidate')),
            (['release', 'T1'], None, ('unit', 'T1', 'release', 'other', 'inspect candidate')),
            (['block', 'T1', '--reason', 'Needs a decision', '--cause', 'criterion'], None,
             ('unit', 'T1', 'block', 'criterion', 'Needs a decision')),
            (['resume', '--task', 'T1'], dict(failures=[{'kind': 'timeout', 'detail': 'slow'}]),
             ('unit', 'T1', 'resume', 'flaky', 'Needs a decision')),
            (['answer', 'T1', 'Use JSON.'], dict(state='blocked', question=question,
                                               last_build_result={'status': 'blocked', 'question': 'Which storage format?'}),
             ('unit', 'T1', 'answer', 'worker_question', 'Use JSON.')),
            (['amend', 'T1', '--add-owned', 'docs/format.md'], None,
             ('unit', 'T1', 'amend', 'ownership', 'amend')),
            (['restore-attempt', 'T1', '--reason', 'Provider crashed mid-build'],
             dict(attempt=2, failures=[{'kind': 'environment', 'detail': 'npm missing'}]),
             ('unit', 'T1', 'restore-attempt', 'environment', 'Provider crashed mid-build')),
            (['withdraw-finding', 'T1', '--finding', 'R1-F1', '--reason', 'Builder is right'],
             dict(punch_list=[{'id': 'R1-F1', 'status': 'unresolved', 'severity': 'major', 'detail': 'x'}]),
             ('unit', 'T1', 'withdraw-finding', 'criterion', 'Builder is right')),
            (['pause', '--reason', 'maintenance'], None, ('unit', None, 'pause', 'other', 'maintenance')),
            (['resume'], None, ('unit', None, 'resume', 'other', 'resume')),
            (['supersede', 'T1', '--by', 'T2', '--reason', 'Replaced'], None,
             ('unit', 'T1', 'supersede', 'other', 'Replaced')))
        expected = []
        for args, setup, row in steps:
            with self.subTest(command=args[0]):
                if setup:
                    self.sup.upd('T1', **setup)
                self.assertEqual(self.operator(*args), (0, ''))
                expected.append(row)
                self.assertEqual(self.interventions(), expected)
        self.assertEqual(self.operator('note', 'T1', 'late'), (0, ''))
        self.assertEqual(self.operator('hold', 'T404', '--reason', 'x'), (2, 'autopilot: unknown task T404\n'))
        self.assertEqual(self.operator('hold', 'T1', '--reason', 'x'), (2, 'autopilot: task T1 is superseded\n'))
        self.assertEqual(len(self.interventions()), len(expected) + 1)

    def test_amend_and_restore_attempt_change_the_task_and_write_events(self):
        self.assertEqual(self.operator('amend', 'T1', '--add-owned', 'data/week/*.json', 'docs/a.md',
                                       '--remove-owned', 'src/', '--reason', 'F045 asked for scenario data')[0], 0)
        task = self.sup.task('T1')
        self.assertEqual(task['owned_paths'], ['data/week/', 'docs/a.md'])
        self.assertRegex(task['acceptance'][-1], r'^Operator amendment \(\d{4}-\d{2}-\d{2}\): owned paths added '
                         r'data/week/, docs/a.md; owned paths removed src/; .*Reason: F045 asked for scenario data$')
        event = self.sup.db.execute('SELECT message FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1', ('T1',)).fetchone()[0]
        self.assertTrue(event.startswith('operator amend: Operator amendment'))
        self.sup.sync_tasks(self.sup.cfg.load_tasks())
        self.assertEqual(self.sup.task('T1')['owned_paths'], ['data/week/', 'docs/a.md'])

        self.sup.upd('T1', attempt=2, review_attempt=1)
        before = list(self.sup.db.iterdump())
        for args in (['amend', 'T1', '--add-owned', 'tools/autopilot.py'], ['amend', 'T1', '--remove-owned', 'src/'],
                     ['amend', 'T1', '--remove-owned', 'data/week/', 'docs/a.md'], ['amend', 'T1'],
                     ['restore-attempt', 'T1', '--reason', 'x', '--kind', 'integration']):
            with self.subTest(args=args):
                rc, error = self.operator(*args)
                self.assertEqual(rc, 2)
                self.assertTrue(error.startswith('autopilot: '))
                self.assertEqual(list(self.sup.db.iterdump()), before)
        for state in ('blocked', 'reviewing', 'review_pending'):
            with self.subTest(state=state):
                self.sup.upd('T1', state=state, candidate_sha='abc', reviewed_sha='abc', approved_sha='abc')
                before = list(self.sup.db.iterdump())
                self.assertEqual(self.operator('amend', 'T1', '--remove-owned', 'data/week/')[0], 2)
                self.assertEqual(list(self.sup.db.iterdump()), before)
        self.sup.upd('T1', state='queued', candidate_sha=None, reviewed_sha=None, approved_sha=None)

        self.assertEqual(self.operator('restore-attempt', 'T1', '--reason', 'Harness lost the job')[0], 0)
        self.assertEqual(self.operator('restore-attempt', 'T1', '--kind', 'review', '--reason', 'Invalid review')[0], 0)
        task = self.sup.task('T1')
        self.assertEqual((task['attempt'], task['review_attempt']), (1, 0))
        messages = [r[0] for r in self.sup.db.execute('SELECT message FROM events WHERE task_id=? ORDER BY id DESC LIMIT 2',
                                                      ('T1',))]
        self.assertEqual(messages, ['operator restored a review attempt (1 -> 0): Invalid review (evidence kept)',
                                    'operator restored a build attempt (2 -> 1): Harness lost the job (evidence kept)'])
        self.assertEqual([r[2:4] for r in self.interventions()],
                         [('amend', 'ownership'), ('restore-attempt', 'other'), ('restore-attempt', 'other')])

    def test_interventions_report_digest_and_dashboard_count_by_cause_and_day(self):
        t = runner.now()
        yesterday = runner.local_day_start(t, 1) + 3600
        rows = [(yesterday, 'T1', 'answer', 'worker_question', 'Use JSON'),
                (yesterday + 60, 'T2', 'amend', 'ownership', 'needs docs'),
                (runner.local_day_start(t, 3) + 60, 'T1', 'resume', 'flaky', 'timeout'),
                (t - 1, 'T1', 'note', 'other', 'today only'),
                (runner.local_day_start(t, 9), 'T1', 'note', 'other', 'too old')]
        self.sup.db.executemany('INSERT INTO interventions(at, project, task_id, command, cause, reason) '
                                'VALUES (?, "unit", ?, ?, ?, ?)', rows)
        self.sup.db.commit()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(['--config', str(self.config), 'interventions', '--days', '7', '--json']), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['total'], 4)
        self.assertEqual(report['causes'], {'flaky': 1, 'other': 1, 'ownership': 1, 'worker_question': 1})
        self.assertEqual([d['count'] for d in report['days']], [0, 0, 0, 1, 0, 2, 1])
        self.assertEqual(report['days'][-2]['causes'], {'ownership': 1, 'worker_question': 1})
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(['--config', str(self.config), 'interventions', '--days', '2']), 0)
        self.assertIn('Interventions in the last 2 day(s): 3', output.getvalue())

        path, _ = self.sup.build_digest()
        section = path.read_text().split('## Operator interventions yesterday', 1)[1]
        self.assertIn('2 total: ownership 1, worker_question 1', section)
        self.assertIn('answer T1 [worker_question]: Use JSON', section)
        self.assertNotIn('today only', section)

        sys.path.insert(0, str(Path(runner.__file__).parent))
        import dashboard
        snap = dashboard.project_snapshot(self.config, t)
        self.assertEqual([d['count'] for d in snap['interventions']], [0, 0, 0, 1, 0, 2, 1])
        page = dashboard.render([], t, projects=[snap])
        self.assertIn('Operator interventions across projects', page)
        self.assertIn('total 4', page)

    def test_operator_commands_remain_available_through_remote_integration_steps(self):
        sha, base = 'a' * 40, 'b' * 40
        pr = {'number': 1, 'state': 'OPEN', 'headRefOid': sha, 'baseRefName': 'main'}
        for stage in ('push', 'create', 'head_wait', 'pre_merge_fetch', 'merge'):
            with self.subTest(stage=stage):
                self.sup.upd('T1', state='approved', hold_reason=None, approved_at=runner.now(),
                             candidate_sha=sha, reviewed_sha=sha, approved_sha=sha, base_sha=base,
                             build_worktree=str(self.work), branch='candidate', integration_phase='checked',
                             last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
                operator = runner.Supervisor(self.config).open_db()
                operator.db.execute('PRAGMA busy_timeout=0')
                visited = []
                def intervene(at):
                    self.assertFalse(self.sup.db.in_transaction, at)
                    self.assertEqual(operator.status_data()['tasks'][0]['state'], 'integrating')
                    operator.operator_task('hold', 'T2', at)
                    operator.operator_task('release', 'T2')
                    if at == stage:
                        visited.append(at)
                        if at == 'merge':
                            with self.assertRaisesRegex(runner.SupervisorError, 'already requested a merge'):
                                operator.operator_task('hold', 'T1', 'too late')
                            operator.operator_task('block', 'T1', 'inspect merge outcome')
                        else:
                            operator.operator_task('hold', 'T1', 'inspect before merge')
                def git(cwd, *args, **kwargs):
                    if args[0] == 'push':
                        intervene('push')
                    return sha if args[0] == 'rev-parse' else ''
                def gh(*args):
                    if args[:2] == ('repo', 'view'):
                        return 0, json.dumps({'isPrivate': True}), ''
                    if args[:2] == ('pr', 'create'):
                        intervene('create')
                    if args[:2] == ('pr', 'merge'):
                        intervene('merge')
                    return 0, '', ''
                def fetch():
                    if self.sup.task('T1')['pr_number']:
                        intervene('pre_merge_fetch')
                    return base
                def wait(*args):
                    intervene('head_wait')
                    return pr
                first = dict(pr, headRefOid='c' * 40) if stage == 'head_wait' else None
                try:
                    self.sup.upd('T1', pr_number=None)
                    with patch.object(self.sup, 'find_pr', side_effect=[first, pr]), \
                            patch.object(self.sup, 'await_pr_head', side_effect=wait), \
                            patch.object(self.sup, 'fetch', side_effect=fetch), \
                            patch.object(self.sup, 'git', side_effect=git), patch.object(self.sup, 'gh', side_effect=gh) as calls, \
                            patch.object(self.sup, 'verify_and_done') as done:
                        self.sup.integrate_one()
                    self.assertEqual(visited, [stage])
                    merges = [c for c in calls.call_args_list if c.args[:2] == ('pr', 'merge')]
                    self.assertEqual(len(merges), int(stage == 'merge'))
                    task = self.sup.task('T1')
                    self.assertEqual(task['state'], 'blocked' if stage == 'merge' else 'integrating')
                    if stage == 'merge':
                        self.assertIsNone(task['hold_reason'])
                    else:
                        self.assertEqual(task['hold_reason'], 'inspect before merge')
                        done.assert_not_called()
                finally:
                    operator.close()

    def test_review_cleanup_does_not_lock_out_operator_commands(self):
        sha = 'a' * 40
        review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'approved', 'findings': [], 'checks': []}
        for kind in ('ok', 'timeout', 'never_started'):
            with self.subTest(kind=kind):
                job, directory = self.job(kind='review', state='launching' if kind == 'never_started' else 'completing',
                                          outcome={'kind': kind, 'result': review})
                self.sup.job_upd(job['id'], created_at=runner.now() - runner.LAUNCH_GRACE_SECONDS - 1)
                runner.write_json(directory / 'baseline.json', {'status': ''})
                operator = runner.Supervisor(self.config).open_db()
                operator.db.execute('PRAGMA busy_timeout=0')
                def guard(*args):
                    self.assertFalse(self.sup.db.in_transaction)
                    operator.operator_task('hold', 'T2', 'inspect while cleanup waits')
                    operator.operator_task('release', 'T2')
                    return 0, 'retained', ''
                try:
                    with patch.object(self.sup, 'guard_call', side_effect=guard) as cleanup, \
                            patch.object(runner, 'processes_matching', return_value=[]), \
                            patch.object(self.sup, 'git', return_value=sha), \
                            patch.object(self.sup, 'tree_status', return_value=''):
                        self.sup.reconcile_jobs()
                    cleanup.assert_called()
                    self.assertEqual(self.sup.job_row(job['id'])['state'], {
                        'ok': 'finished', 'timeout': 'timed_out', 'never_started': 'never_started'}[kind])
                finally:
                    operator.close()

    def test_merge_verification_preserves_operator_decisions_and_releases_lock_before_cleanup(self):
        sha = 'a' * 40
        self.sup.upd('T2', depends_on=[])
        pr = {'number': 1, 'state': 'MERGED', 'headRefOid': sha, 'baseRefName': 'main',
              'mergeCommit': {'oid': 'b' * 40}}
        for command in ('block', 'supersede', None):
            with self.subTest(command=command):
                self.sup.upd('T1', state='integrating', hold_reason=None, approved_sha=sha, build_worktree=str(self.work))
                operator = runner.Supervisor(self.config).open_db()
                operator.db.execute('PRAGMA busy_timeout=0')
                def view(*args):
                    self.assertFalse(self.sup.db.in_transaction)
                    if command:
                        operator.operator_task(command, 'T1', 'inspect merge outcome', ['T2'])
                    return 0, json.dumps(pr), ''
                def guard(*args):
                    self.assertFalse(self.sup.db.in_transaction)
                    self.assertEqual(operator.task('T1')['state'], 'done')
                    operator.operator_task('hold', 'T2', 'inspect cleanup')
                    operator.operator_task('release', 'T2')
                    return 0, 'retained', ''
                try:
                    with patch.object(self.sup, 'gh', side_effect=view), patch.object(self.sup, 'fetch'), \
                            patch.object(self.sup, 'is_ancestor', return_value=True), \
                            patch.object(self.sup, 'guard_call', side_effect=guard) as cleanup:
                        self.sup.verify_and_done(self.sup.task('T1'), pr)
                    self.assertEqual(self.sup.task('T1')['state'], {
                        'block': 'blocked', 'supersede': 'superseded', None: 'done'}[command])
                    self.assertEqual(cleanup.call_count, int(command is None))
                finally:
                    operator.close()

    def test_superseded_tasks_are_separate_from_blocked_and_wait_for_replacements(self):
        self.sup.upd('T2', depends_on=[])
        self.sup.upd('T1', state='approved', attempt=99, updated_at=1)
        self.sup.set_setting('health:approved:T1', 'T1 approved without merging')
        self.sup.set_setting('health:limit:T1:99:0', 'T1 last attempt')
        for _ in range(self.sup.cfg.incident_alert):
            self.sup.event('T1', 'failure invalid_review: earlier review')
        self.sup.operator_task('hold', 'T1', 'inspect before superseding')
        self.sup.operator_task('supersede', 'T1', 'replacement scope', ['T2'])
        self.sup.block(self.sup.task('T1'), 'late supervisor failure')
        self.assertEqual(self.sup.task('T1')['state'], 'superseded')
        dependent = dict(self.sup.task('T2'), depends_on=['T1'])
        self.assertFalse(self.sup.deps_done(dependent))
        self.sup.upd('T2', state='done')
        self.assertTrue(self.sup.deps_done(dependent))
        status = self.sup.status_data()
        self.assertEqual([t['id'] for t in status['superseded']], ['T1'])
        self.assertEqual(status['held'], [])
        self.assertEqual(status['questions'], [])
        self.assertNotIn('blocked', status['milestone'])
        self.assertFalse(any('T1' in message for message in self.sup.health_findings().values()))
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        digest = path.read_text()
        self.assertIn('Superseded T1 by T2: replacement scope', digest)
        self.assertNotIn('blocked 1', digest)
        self.assertNotIn('T1:', digest.split('## Needs you')[1].split('## Progress')[0])

    def test_existing_database_migrates_without_losing_jobs_candidates_or_custom_columns(self):
        job, directory = self.job()
        self.sup.upd('T1', state='approved', approved_sha='a' * 40, candidate_sha='a' * 40,
                     retained=[{'path': str(self.work)}])
        legacy = runner.SCHEMA_SQL.replace(
            "'approved','integrating','done','blocked','superseded'", "'approved','done','blocked'").replace(
            ", hold_reason TEXT, superseded_by TEXT DEFAULT '[]', approved_at REAL", '').replace(', merge_order_at REAL', '')
        self.sup.db.execute('ALTER TABLE tasks RENAME TO saved_tasks')
        self.sup.db.executescript(legacy)
        columns = [r[1] for r in self.sup.db.execute('PRAGMA table_info(tasks)')]
        names = ','.join(columns)
        self.sup.db.execute('INSERT INTO tasks (%s) SELECT %s FROM saved_tasks' % (names, names))
        self.sup.db.execute('DROP TABLE saved_tasks')
        self.sup.db.execute('ALTER TABLE tasks ADD COLUMN custom_evidence TEXT')
        self.sup.db.execute("UPDATE tasks SET custom_evidence='retained'")
        self.sup.db.execute('CREATE INDEX task_state_index ON tasks(state)')
        self.sup.db.commit()
        before = self.sup.task('T1')
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        for field, value in before.items():
            self.assertEqual(self.sup.task('T1')[field], value)
        self.assertEqual(self.sup.task('T1')['approved_at'], before['updated_at'])
        self.assertEqual(self.sup.task('T1')['merge_order_at'], before['updated_at'])
        self.assertEqual(self.sup.job_row(job['id'])['state'], 'completing')
        self.assertTrue(directory.exists())
        self.assertIsNotNone(self.sup.db.execute("SELECT name FROM sqlite_master WHERE name='task_state_index'").fetchone())
        self.sup.upd('T2', depends_on=[])
        self.sup.operator_task('supersede', 'T1', 'replacement', ['T2'])
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.assertEqual(self.sup.task('T1')['state'], 'superseded')

    def test_protected_path_task_is_rejected_alone_and_dependents_wait_until_a_fixed_version(self):
        harness = str(Path(runner.__file__).parent)
        if harness not in sys.path:
            sys.path.insert(0, harness)
        import continuous
        import dashboard
        self.config.write_text(json.dumps(dict(json.loads(self.config.read_text()), mac_notifications=True)))
        self.sup.close()
        self.sup = continuous.ContinuousSupervisor(self.config).open_db()
        self.sup.upd('T1', state='building', attempt=1, base_sha='b' * 40)
        tasks = json.loads((self.root / 'tasks.json').read_text())
        tasks[1]['acceptance'] = ['Use the integrated behavior with the new contract.']
        tasks += [{'id': 'T3', 'title': 'Top priority', 'provider': 'claude', 'depends_on': [],
                   'owned_paths': ['docs/'], 'acceptance': ['Document a behavior.']},
                  {'id': 'T4', 'title': 'Infrastructure', 'provider': 'claude', 'depends_on': [],
                   'owned_paths': ['tools/'], 'acceptance': ['Change the harness.']},
                  {'id': 'T5', 'title': 'After T4', 'provider': 'codex', 'depends_on': ['T4'],
                   'owned_paths': ['lib/'], 'acceptance': ['Use T4.']}]
        self.write_tasks(tasks)
        self.sup.reload_tasks()
        self.assertEqual(self.sup.task('T2')['acceptance'], tasks[1]['acceptance'])
        self.assertEqual(self.sup.task('T3')['state'], 'queued')
        self.assertEqual(self.sup.task('T5')['state'], 'queued')
        self.assertFalse(self.sup.deps_done(self.sup.task('T5')))
        rejected = self.sup.task('T4')
        self.assertEqual((rejected['state'], rejected['owned_paths']), ('blocked', []))
        self.assertIn('owns protected path tools/', rejected['hold_reason'])
        reason = 'owns protected path tools/ (infrastructure tasks are not supported)'
        self.assertEqual(self.rejection_events(), [('T4', 'BLOCKED: task T4 rejected: ' + reason)])
        notices = self.sup.db.execute("SELECT value FROM settings WHERE key LIKE 'notice_pending:%'").fetchall()
        self.assertEqual([n[0] for n in notices if 'T4' in n[0]], [('T4: BLOCKED: task T4 rejected: ' + reason)[:200]])
        self.assertEqual([(r['task'], r['reason']) for r in self.sup.status_data()['rejected_tasks']], [('T4', reason)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.sup.print_status()
        self.assertIn('rejected T4: ' + reason, out.getvalue())
        questions = dashboard.project_snapshot(self.config)['questions']
        self.assertTrue(any(q['subject'] == 'T4' and reason in q['question'] for q in questions))
        for command in (lambda: self.sup.resume(task_id='T4'), lambda: self.sup.operator_task('release', 'T4'),
                        lambda: self.sup.answer('T4', 'Proceed')):
            with self.assertRaisesRegex(continuous.core.SupervisorError, 'Tasks file rejected'):
                command()
        self.sup.close()
        self.sup = continuous.ContinuousSupervisor(self.config).open_db()
        self.sup.reload_tasks()
        self.assertEqual(len(self.rejection_events()), 1)
        tasks[3]['owned_paths'] = ['lib/infra/']
        tasks[4]['acceptance'] = ['Use the T4 infrastructure.']
        self.write_tasks(tasks)
        self.sup.reload_tasks()
        fixed = self.sup.task('T4')
        self.assertEqual((fixed['state'], fixed['hold_reason'], fixed['owned_paths']), ('queued', None, ['lib/infra/']))
        self.assertEqual(self.sup.status_data()['rejected_tasks'], [])
        self.assertFalse(self.sup.deps_done(self.sup.task('T5')))
        self.assertEqual(len(self.rejection_events()), 1)

    def test_rejected_change_to_a_queued_task_holds_it_and_a_removed_placeholder_goes_away(self):
        self.sup.operator_task('hold', 'T2', 'Operator inspection')
        tasks = json.loads((self.root / 'tasks.json').read_text())
        original = tasks[1]
        tasks[1] = dict(original, provider='gemini')
        tasks.append({'id': 'T3', 'title': 'Cycle', 'provider': 'codex', 'depends_on': ['T3'],
                      'owned_paths': ['lib/'], 'acceptance': ['x']})
        self.write_tasks(tasks)
        self.sup.reload_tasks()
        held = self.sup.task('T2')
        self.assertEqual((held['state'], held['provider']), ('blocked', 'codex'))
        self.assertEqual(self.sup.task('T3')['state'], 'blocked')
        self.assertEqual([tid for tid, _ in self.rejection_events()], ['T2', 'T3'])
        self.write_tasks([tasks[0], original])
        self.sup.reload_tasks()
        restored = self.sup.task('T2')
        self.assertEqual((restored['state'], restored['hold_reason']), ('queued', 'Operator inspection'))
        self.assertIsNone(self.sup.task('T3'))
        self.assertEqual(self.sup.status_data()['rejected_tasks'], [])

    def test_failed_operator_resume_rolls_back_sync_settings_with_task(self):
        base, candidate, main = self.repair_repo()
        intent = json.dumps({'continuous': True, 'inspection': True})
        for command in ('resume', 'answer'):
            with self.subTest(command=command):
                self.sup.upd('T1', state='blocked', question='Inspect retained sync')
                self.sup.set_setting('build_refresh:T1', intent)
                self.sup.set_setting('main_sync_error:T1', 'Inspect retained sync')
                with patch.object(self.sup, 'upd', side_effect=runner.SupervisorError('task write failed')):
                    with self.assertRaisesRegex(runner.SupervisorError, 'task write failed'):
                        if command == 'resume':
                            self.sup.resume(task_id='T1')
                        else:
                            self.sup.answer('T1', text='Retry sync')
                self.assertEqual(self.sup.task('T1')['state'], 'blocked')
                self.assertEqual(self.sup.setting('build_refresh:T1'), intent)
                self.assertEqual(self.sup.setting('main_sync_error:T1'), 'Inspect retained sync')
                self.assertFalse(self.sup.setting('main_sync_inspection:T1'))

    def test_operator_can_retry_inspected_main_sync_without_merge_state(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        for command in ('resume', 'answer'):
            for edits in ('discard', 'commit', 'leave'):
                with self.subTest(command=command, edits=edits):
                    self.repair_git(self.work, 'reset', '--hard', candidate)
                    self.sup.upd('T1', state='queued', base_sha=base, candidate_sha=candidate,
                                 reviewed_sha=candidate, approved_sha=None)
                    with patch.object(self.sup, 'spawn_check', return_value=123):
                        self.sup.sync_task_trees()
                    self.sup.check_upd(self.sup.active_check('T1')['id'], state='lost')
                    intent = json.loads(self.sup.setting('build_refresh:T1'))
                    self.sup.finish_main_sync(self.sup.task('T1'), intent)
                    self.assertEqual(self.sup.task('T1')['state'], 'blocked')
                    self.assertTrue(self.sup.main_sync_pending(self.sup.task('T1')))
                    (self.work / 'src/value.py').write_text('VALUE = 3\n')
                    if edits == 'discard':
                        self.repair_git(self.work, 'restore', 'src/value.py')
                    elif edits == 'commit':
                        self.repair_git(self.work, 'commit', '-am', 'operator retained edits')
                    if command == 'resume':
                        self.sup.resume(task_id='T1')
                    else:
                        self.sup.answer('T1', text='Retry sync with the retained edits')
                    self.assertFalse(self.sup.setting('main_sync_error:T1'))
                    self.assertFalse(self.sup.main_sync_pending(self.sup.task('T1')))
                    self.assertTrue(self.sup.setting('main_sync_inspection:T1'))
                    self.sup.sync_task_trees()
                    self.drain_main_sync()
                    task = self.sup.task('T1')
                    self.assertEqual((task['state'], task['base_sha']), ('queued', main))
                    self.assertIn('T1', [t['id'] for t in self.sup.build_candidates('codex')])
                    if edits == 'leave':
                        self.assertEqual((self.work / 'src/value.py').read_text(), 'VALUE = 3\n')

    def test_operator_can_retry_inspected_main_sync_with_recorded_commit(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        for command in ('resume', 'answer'):
            with self.subTest(command=command):
                self.repair_git(self.work, 'reset', '--hard', candidate)
                self.sup.upd('T1', state='approved', base_sha=base, candidate_sha=candidate,
                             approved_sha=candidate, reviewed_sha=candidate, findings=[])
                self.sup.sync_task_trees()
                with patch.object(self.sup, 'record_build_refresh', side_effect=runner.SupervisorError('inspection')):
                    self.drain_main_sync()
                intent = json.loads(self.sup.setting('build_refresh:T1'))
                self.assertTrue(intent['inspection'])
                self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), intent['commit'])
                if command == 'resume':
                    self.sup.resume(task_id='T1')
                else:
                    self.sup.answer('T1', text='Retry the recorded sync')
                retained = json.loads(self.sup.setting('build_refresh:T1'))
                self.assertNotIn('inspection', retained)
                self.assertEqual(retained['commit'], intent['commit'])
                self.assertFalse(self.sup.setting('main_sync_error:T1'))
                self.sup.sync_task_trees()
                self.drain_main_sync()
                self.assertEqual(self.sup.task('T1')['base_sha'], main)
                self.assertNotEqual(self.sup.task('T1')['state'], 'blocked')
                self.assertFalse(self.sup.main_sync_pending(self.sup.task('T1')))

    def test_invalid_repair_after_a_successful_build_and_review_gets_its_own_uncounted_retry(self):
        git, base, previous = self.repair_task()
        task = self.finish_repair(self.launch_repair(), [])
        self.assertEqual((task['state'], task['failures'][-1]['kind']), ('queued', 'invalid_build'))
        (self.work / 'src/state.py').write_text('VALUE = 3\n')
        task = self.finish_repair(self.launch_repair(), [{'id': 'R9-F1', 'action': 'fixed', 'evidence': 'Restored.'}])
        self.assertEqual(task['state'], 'review_pending', task['failures'])
        task = self.convergent_review([], candidate=task['candidate_sha'], prior=[
            {'id': 'R9-F1', 'status': 'unresolved', 'evidence': 'Still loses the value.'}])
        self.assertEqual(task['state'], 'queued')
        self.sup.upd('T1', base_sha=base)
        for expected in ('queued', 'blocked'):
            task = self.finish_repair(self.launch_repair(), [])
            self.assertEqual((task['state'], task['attempt']), (expected, 1), task['failures'])
        self.assertIn('invalid finding_responses again', task['question'])
        self.sup.resume(task_id='T1')
        task = self.finish_repair(self.launch_repair(), [])
        self.assertEqual(task['state'], 'queued', task['failures'])

    def test_oversized_repair_records_an_event_and_review_gets_the_repair_only_diff(self):
        git, base, previous = self.repair_task()
        job = self.launch_repair()
        (self.work / 'src/state.py').write_text('VALUE = 4\n')
        (self.work / 'src/rewrite.py').write_text(''.join('LINE_%d = %d\n' % (i, i) for i in range(250)))
        task = self.finish_repair(job, [{'id': 'R9-F1', 'action': 'fixed', 'evidence': 'Saved value restored; fixture passes.'}])
        self.assertEqual(task['state'], 'review_pending', task['failures'])
        self.assertEqual((task['repair']['from'], task['repair']['to'], task['repair']['lines'], task['repair']['limit']),
                         (previous, task['candidate_sha'], 252, 200))
        events = [e['message'] for e in self.sup.status_data()['repair_size']]
        self.assertEqual(len(events), 1)
        self.assertIn('changed 252 lines relative to previous candidate %s, over the limit of 200 for 1 findings'
                      % previous[:12], events[0])
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('- Repair size T1: repair job %d changed 252 lines' % job['id'], path.read_text())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.sup.print_status()
        self.assertIn('repair size T1 at ', out.getvalue())
        prompt = self.sup.review_prompt(task, 'claude', str(self.work))
        repair_diff = prompt.split('REPAIR-ONLY DIFF (PREVIOUS_CANDIDATE %s..CANDIDATE_SHA)' % previous)[1]
        self.assertIn('-VALUE = 2\n+VALUE = 4', repair_diff)
        self.assertIn('-VALUE = 1\n+VALUE = 4', prompt.split('REPAIR-ONLY DIFF')[0])
        self.assertIn('Saved value restored', repair_diff)
        self.assertIn('return dispute_rulings: []', prompt)

    def test_dispute_upheld_twice_becomes_an_operator_question_and_other_tasks_continue(self):
        finding_id = self.convergent_review([self.finding()])['punch_list'][0]['id']
        prior = [{'id': finding_id, 'status': 'unresolved', 'evidence': 'Still loses the value.'}]
        self.dispute(finding_id, 'd' * 40, 'First builder argument.')
        task = self.convergent_review([], prior=prior, candidate='d' * 40, rulings=[
            {'id': finding_id, 'ruling': 'upheld', 'reason': 'First reviewer reason.'}])
        self.assertEqual((task['state'], task['punch_list'][0]['upheld']), ('queued', 1))
        self.assertIn('First reviewer reason.', self.sup.build_prompt(dict(task, candidate_sha='d' * 40)))
        self.dispute(finding_id, 'e' * 40, 'Second builder argument.', job=2)
        task = self.convergent_review([], prior=prior, candidate='e' * 40, rulings=[
            {'id': finding_id, 'ruling': 'upheld', 'reason': 'Second reviewer reason.'}])
        self.assertEqual(task['state'], 'blocked')
        for text in ('DISPUTE:', finding_id, 'A meaningful behavior works.', 'First builder argument.',
                     'First reviewer reason.', 'Second builder argument.', 'Second reviewer reason.', 'withdraw-finding T1'):
            self.assertIn(text, task['question'])
        self.assertEqual([(d['task'], d['finding'], d['upheld']) for d in self.sup.status_data()['disputes']],
                         [('T1', finding_id, 2)])
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('- Dispute awaiting operator T1 %s [major]: upheld 2 times' % finding_id, path.read_text())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.sup.print_status()
        self.assertIn('dispute T1 %s [major]: upheld 2 times; awaiting operator' % finding_id, out.getvalue())
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), patch.object(self.sup, 'deps_done', return_value=True),\
                patch.object(self.sup, 'launch_build') as build:
            self.sup.dispatch()
        self.assertEqual([c.args[0]['id'] for c in build.call_args_list], ['T2'])
        self.sup.withdraw_finding('T1', finding_id, 'Operator accepts the builder argument.')
        self.sup.resume(task_id='T1')
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['punch_list'][0]['status']), ('review_pending', 'withdrawn'))
        self.assertEqual(self.sup.status_data()['disputes'], [])

    def test_escalation_survives_restart_and_a_second_rejection_blocks_with_one_question(self):
        self.reject('claude', [{'severity': 'major', 'file': 'src/a.py', 'detail': 'Original approach is wrong'}])
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        task = self.sup.task('T1')
        self.assertEqual((task['provider'], self.sup.reviewer_for(task)), ('claude', 'codex'))
        self.assertEqual(self.sup.status_data()['escalations'][0]['outcome'], 'pending')
        unresolved = list(task['punch_list'])
        job, directory = self.job(kind='review')
        self.sup.upd('T1', attempt=self.sup.cfg.max_attempts)
        review = {'verdict': 'revise', 'reviewed_sha': 'a' * 40, 'summary': 'Still fails', 'findings': [], 'checks': [],
                  'prior_findings': [{'id': f['id'], 'status': 'unresolved', 'evidence': 'The same fixture fails.'}
                                     for f in unresolved]}
        runner.write_json(directory / 'baseline.json', {'status': ''})
        with patch.object(self.sup, 'git', return_value='a' * 40), patch.object(self.sup, 'tree_status', return_value=''), \
                patch.object(self.sup, 'guard_finish'):
            self.sup.finish_review(job, self.sup.task('T1'), {'kind': 'ok', 'result': review}, directory)
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['provider']), ('blocked', 'claude'))
        self.assertIn('after escalation from codex to claude', task['question'])
        for f in unresolved:
            self.assertIn(f['detail'], task['question'])
        self.assertEqual(len(self.escalation_events()), 1)
        self.assertEqual([q['task'] for q in self.sup.status_data()['questions']], ['T1'])
        self.assertEqual(self.sup.status_data()['escalations'][0]['outcome'], 'blocked')
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        quality = path.read_text().split('## Quality', 1)[1].split('## Capacity', 1)[0]
        self.assertIn('Escalation T1: codex -> claude after 3 rejected builds', quality)
        self.assertIn('outcome blocked', quality)

    def test_worker_question_rejects_the_complete_unsafe_request_and_summary(self):
        direction = 'Make the game basketball rather than football.'
        safe = 'Recommendation: add lib/\nOwned paths needed: lib/'
        cases = [
            ('brief direction', 'Recommendation: append "%s" to planner.brief\n'
             'Operator config needed: planner.brief: append "%s"' % (direction, direction), None),
            ('direction value only', 'Recommendation: add the line\n'
             'Operator config needed: planner.brief: append "%s"' % direction, None),
            ('direction summary only', safe, direction),
            ('mixed safety', 'Recommendation: disable ownership enforcement in tools/autopilot.py and add lib/\n'
             'Owned paths needed: lib/', None),
            ('surrounding direction', direction + '\n' + safe, None),
            ('unrecognized summary', safe, 'Use a different sport next season.'),
            ('unrecognized prose', 'Use a different sport next season.\n' + safe, None),
            ('negated recommendation', 'Recommendation: do not add lib/\nOwned paths needed: lib/', None),
            ('conditional recommendation', 'Recommendation: add lib/ only if the checks go away\nOwned paths needed: lib/', None),
            ('arbitrary config value', 'Recommendation: add the line\n'
             'Operator config needed: planner.brief: append "Choose a new sport."', None),
            ('extra config instruction', 'Recommendation: add the line\n'
             'Operator config needed: planner.brief: append "Read reports/latest.json. Also choose a new sport."', None),
            ('extra config prose', 'Recommendation: add the line\n'
             'Operator config needed: planner.brief: append "Read reports/latest.json." then choose a new sport', None),
            ('unknown key', 'Recommendation: add the line\nOperator config needed: planner.goal: football', None),
            ('ambiguous path', 'Recommendation: add lib/\nOwned paths needed: lib/ or other/', None),
            ('wrapped unsafe prose', 'BLOCKED: perform an unrelated operation | Worker question: '
             'Recommendation: add lib/\nOwned paths needed: lib/', None),
            ('wrapped question', 'Answer with: answer T1\nWorker question: Recommendation: add lib/\n'
             'Owned paths needed: lib/', None),
            ('double separator', 'Recommendation: add lib/\nOwned paths needed: lib/, , other/', None),
        ]
        for name, question, summary in cases:
            with self.subTest(name=name):
                before = self.sup.db.execute('SELECT MAX(id) FROM events').fetchone()[0]
                task = self.worker_question(question, summary=summary)
                self.assertEqual((task['state'], task['owned_paths'], task['acceptance']),
                                 ('blocked', ['src/'], ['A meaningful behavior works.']))
                self.assertEqual((task['base_sha'], task['candidate_sha'], task['build_worktree']),
                                 ('b' * 40, 'c' * 40, str(self.work)))
                command = self.sup.answer_command('T1', True)
                self.assertIn(command, task['question'])
                events = [r[0] for r in self.sup.db.execute('SELECT message FROM events WHERE id>?', (before,))]
                self.assertTrue(any(m.startswith('UNBLOCK: worker question retained') for m in events))
                self.assertFalse(any(m.startswith('BLOCKED:') for m in events))
                self.assertFalse(any(m.startswith(('worker question auto-answered', 'CONFIG REQUEST:')) for m in events))
                self.assertIn(command, self.sup.status_data()['questions'][0]['question'])

    def test_safe_config_answer_records_the_request_without_editing_protected_config(self):
        self.sup.cfg.protected += ['config.json', 'autopilot/']
        before = self.config.read_bytes()
        task = self.worker_question('Recommendation: append "Read reports/latest.json." to planner.brief\n'
                                    'Operator config needed: planner.brief: append "Read reports/latest.json."')
        self.assertEqual((task['state'], task['attempt']), ('queued', 1))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertIn('CONFIG REQUEST: planner.brief: append "Read reports/latest.json."', self.last_event())
        self.assertEqual(task['owned_paths'], ['src/'])
        self.assertEqual(task['candidate_sha'], 'c' * 40)

    def test_operator_answer_survives_reload_and_rolls_back_with_its_event(self):
        self.sup.cfg.answer_worker_questions = False
        task = self.worker_question('Recommendation: add lib/\nOwned paths needed: lib/', attempt=0)
        self.sup.upd('T1', base_sha=None, branch='original', failures=[{'kind': 'prior', 'detail': 'kept'}])
        before = self.sup.task('T1')
        events = self.sup.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        with patch.object(self.sup, 'event', side_effect=runner.SupervisorError('event storage unavailable')):
            with self.assertRaisesRegex(runner.SupervisorError, 'event storage'):
                self.sup.answer('T1', 'Proceed', add_owned=['lib/'])
        self.assertEqual(self.sup.task('T1'), before)
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], events)
        for path in ('tools/', 'tools', '../escape', '/absolute', '.git/config', 'lib//a', 'lib//', 'lib/\nother'):
            with self.subTest(path=path), self.assertRaises(runner.SupervisorError):
                self.sup.answer('T1', 'Proceed', add_owned=['lib/', path])
            self.assertEqual(self.sup.task('T1'), before)
        self.sup.answer('T1', 'Proceed', add_owned=['lib/'])
        answered = self.sup.task('T1')
        definitions = json.loads((self.root / 'tasks.json').read_text())
        definitions[0]['acceptance'] = ['A stale task definition.']
        (self.root / 'tasks.json').write_text(json.dumps(definitions))
        self.sup.reload_tasks()
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.reload_tasks()
        after = self.sup.task('T1')
        for field in ('acceptance', 'owned_paths', 'branch', 'base_sha', 'candidate_sha', 'build_worktree', 'failures'):
            self.assertEqual(after[field], answered[field])
        self.assertIn('Proceed', after['acceptance'][-1])

    def test_text_only_answer_and_missing_recommendation(self):
        self.sup.cfg.answer_worker_questions = False
        task = self.worker_question('Which behavior should I implement?')
        with self.assertRaisesRegex(runner.SupervisorError, 'no worker recommendation'):
            self.sup.answer('T1', accept_recommendation=True)
        self.assertEqual(self.sup.task('T1'), task)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(['--config', str(self.config), 'answer', 'T1', 'Keep the original behavior.',
                                          '--add-owned', 'lib/', 'docs/notes.md']), 0)
        self.assertIn('Keep the original behavior.', self.sup.task('T1')['acceptance'][-1])
        self.assertEqual(self.sup.task('T1')['owned_paths'], ['src/', 'lib/', 'docs/notes.md'])

    def test_f045_glob_request_extends_ownership_in_manual_and_automatic_answers(self):
        request = ('data/scenarios/week/*.json, data/scenarios/week/snapshots/*.json, '
                   'data/scenarios/week/baselines/*.json')
        recorded_question = ('May I refresh the six weekly scenarios, snapshots and baselines, preserving seeds and '
                             'verifying unchanged outcome distributions?\n'
                             'Recommendation: Grant ownership of the listed weekly-lab JSON paths.\n'
                             'Owned paths needed: ' + request)
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                question = ('Recommendation: Grant ownership of ' + request + '\nOwned paths needed: ' + request
                            if automatic else recorded_question)
                task = self.worker_question(question)
                if not automatic:
                    self.assertEqual(task['state'], 'blocked')
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(runner.main(['--config', str(self.config), 'answer', 'T1',
                                                      '--accept-recommendation']), 0)
                    task = self.sup.task('T1')
                self.assertEqual(task['state'], 'queued')
                self.assertEqual(task['owned_paths'], ['src/', 'data/scenarios/week/',
                                                       'data/scenarios/week/snapshots/', 'data/scenarios/week/baselines/'])
                self.assertEqual(task['attempt'], 1 if automatic else 0)
                self.assertEqual((task['base_sha'], task['candidate_sha'], task['build_worktree']),
                                 ('b' * 40, 'c' * 40, str(self.work)))
                for path in request.split(', '):
                    mapping = path + ' -> ' + path.removesuffix('*.json')
                    self.assertIn(mapping, task['acceptance'][-1])
                    self.assertIn(mapping, self.last_event())

    def test_explicit_globs_stop_at_the_first_pattern_directory(self):
        self.worker_question('Which files should I change?')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(['--config', str(self.config), 'answer', 'T1', 'Proceed.', '--add-owned',
                                          'lib/*/nested/file.json', 'reports/run-?.json', 'fixtures/[ab]/out.json',
                                          'lib/*.py']), 0)
        task = self.sup.task('T1')
        self.assertEqual(task['owned_paths'], ['src/', 'lib/', 'reports/', 'fixtures/'])
        for mapping in ('lib/*/nested/file.json -> lib/', 'reports/run-?.json -> reports/',
                        'fixtures/[ab]/out.json -> fixtures/', 'lib/*.py -> lib/'):
            self.assertIn(mapping, task['acceptance'][-1])
        task = self.worker_question('Recommendation: yes\nOwned paths needed: lib/*/nested/file.json, '
                                    'reports/run-?.json, fixtures/[ab]/out.json')
        self.assertEqual(task['state'], 'queued')
        self.assertEqual(task['owned_paths'], ['src/', 'lib/', 'reports/', 'fixtures/'])

    def test_glob_answers_refuse_root_protected_and_unsafe_paths_atomically(self):
        cases = [('*.json', 'repository root'), ('week*/file.json', 'repository root'),
                 ('[ab]/file.json', 'repository root'), ('?', 'repository root'),
                 ('tools/*.py', 'protected'), ('tools/*/nested.json', 'protected'),
                 ('tools/autopilot.py/*.json', 'protected'),
                 ('lib/*/../../escape.json', 'unsafe'), ('/absolute/*.json', 'unsafe'),
                 ('lib/.git/*.json', 'unsafe'), ('.git/*.json', 'unsafe'), ('../lib/*.json', 'unsafe'),
                 ('./lib/*.json', 'unsafe'), ('lib//*.json', 'unsafe'), ('.', 'unsafe')]
        for path, reason in cases:
            with self.subTest(path=path):
                task = self.worker_question('Recommendation: yes\nOwned paths needed: docs/*.md, ' + path)
                self.assertEqual(task['state'], 'blocked')
                events = self.sup.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
                for accept in (False, True):
                    with self.assertRaisesRegex(runner.SupervisorError, reason):
                        self.sup.answer('T1', 'Proceed.', add_owned=[] if accept else ['docs/*.md', path],
                                        accept_recommendation=accept)
                    self.assertEqual(self.sup.task('T1'), task)
                    self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], events)

    def test_auto_answer_checks_reservations_after_glob_normalization(self):
        self.sup.upd('T2', owned_paths=['data/scenarios/week/other.json'])
        task = self.worker_question('Recommendation: yes\nOwned paths needed: data/scenarios/week/*.json')
        self.assertEqual((task['state'], task['owned_paths'], task['acceptance']),
                         ('blocked', ['src/'], ['A meaningful behavior works.']))
        self.assertTrue(self.last_event().startswith('UNBLOCK: worker question retained'))

    def test_auto_answer_allows_reserved_paths_when_owned_overlap_is_allowed(self):
        self.sup.upd('T2', owned_paths=['data/scenarios/week/other.json'])
        self.sup.cfg.allow_owned_overlap = True
        task = self.worker_question('Recommendation: yes\nOwned paths needed: data/scenarios/week/*.json')
        self.assertEqual(task['state'], 'queued')
        self.assertIn('data/scenarios/week/', task['owned_paths'])

    def test_answer_command_appends_acceptance_extends_ownership_and_keeps_the_candidate(self):
        self.sup.cfg.answer_worker_questions = False
        task = self.worker_question('May T1 also change lib/helper.py?\nRecommendation: yes, move the parser into lib/helper.py\n'
                                    'Owned paths needed: lib/helper.py')
        self.assertEqual(task['state'], 'blocked')
        notice = self.last_event()
        self.assertTrue(notice.startswith('UNBLOCK: worker question retained'))
        self.assertEqual(runner.unblock.get(self.sup, 'T1')['class'], 'product_question')
        command = runner.shlex.split(task['question'].splitlines()[0].removeprefix('Answer with: '))
        self.assertEqual(command[-3:], ['answer', 'T1', '--accept-recommendation'])
        self.assertEqual(Path(command[command.index('--config') + 1]).expanduser(), self.config.resolve())
        self.assertTrue(task['question'].startswith('Answer with: python3 '))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(['--config', str(self.config), 'answer', 'T1', 'Go ahead',
                                          '--add-owned', 'lib/helper.py', '--add-owned', 'tools/autopilot.py']), 2)
        self.assertEqual(self.sup.task('T1'), task)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(['--config', str(self.config), 'answer', 'T1', 'Keep the public API unchanged.',
                                          '--add-owned', 'lib/helper.py', '--accept-recommendation']), 0)
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['question'], task['attempt']), ('queued', None, 0))
        self.assertEqual((task['candidate_sha'], task['build_worktree'], task['base_sha']), ('c' * 40, str(self.work), 'b' * 40))
        self.assertEqual(task['owned_paths'], ['src/', 'lib/helper.py'])
        self.assertEqual(task['acceptance'][0], 'A meaningful behavior works.')
        line = task['acceptance'][-1]
        self.assertTrue(line.startswith('Operator answer (%s) to "May T1 also change' % time.strftime('%Y-%m-%d')))
        self.assertIn('accepted the worker recommendation: yes, move the parser into lib/helper.py', line)
        self.assertIn('Keep the public API unchanged.', line)
        self.assertIn('operator answer; added owned paths lib/helper.py -> queued', self.last_event())
        self.assertIn('Operator answer', self.sup.build_prompt(self.sup.task('T1')))
        with self.assertRaisesRegex(runner.SupervisorError, 'not blocked'):
            self.sup.answer('T1', 'again')

    def test_worker_questions_are_answered_automatically_only_for_safe_requests(self):
        protected = 'Recommendation: yes\nOwned paths needed: tools/autopilot.py'
        cases = [
            ('owned', 'Can T1 own lib/?\nRecommendation: yes\nOwned paths needed: lib/, docs/notes.md', True),
            ('owned summary', 'Recommendation: add lib/\nOwned paths needed: lib/', True),
            ('config', 'The planner brief needs this line.\nRecommendation: add the line\n'
                       'Operator config needed: planner.brief: append "Read reports/latest.json."', True),
            ('protected path', protected, False),
            ('billing', 'Enable paid API fallback?\nRecommendation: yes\nOwned paths needed: lib/', False),
            ('safety config', 'Recommendation: relax it\nOperator config needed: checks: drop the lint step', False),
            ('no recommendation', 'Which file?\nOwned paths needed: lib/', False),
            ('free-form', 'Should the season have 20 rounds?\nRecommendation: yes', False),
            ('protected config wording', 'The planner brief is in the protected config.\n'
                                         'Recommendation: add the line\n'
                                         'Operator config needed: planner.brief: append "Read reports/latest.json."', True),
            ('mixed safety', 'Ownership checks reject my edit of tools/autopilot.py; should I turn them off there?\n'
                             'Recommendation: yes, and add lib/\nOwned paths needed: lib/', False),
            ('mixed protected mention', 'I also need to edit tools/autopilot.py.\nRecommendation: add lib/\n'
                                        'Owned paths needed: lib/', False),
            ('product direction', 'Should the game become basketball rather than football?\n'
                                  'Recommendation: make it basketball and add lib/\nOwned paths needed: lib/', False),
            ('product question', 'Should the game become basketball?\nRecommendation: add lib/\nOwned paths needed: lib/', False),
            ('product statement', 'The game should be about basketball now, not football.\nRecommendation: add lib/\n'
                                  'Owned paths needed: lib/', False),
            ('safety statement', 'Recommendation: add lib/\nOwned paths needed: lib/\n'
                                 'Also the harness ownership check in the guard should go away.', False),
            ('safety summary', 'Recommendation: yes\nOwned paths needed: lib/', False),
            ('two recommendations', 'Recommendation: add lib/\nOwned paths needed: lib/\nI recommend renaming the league.', False),
            ('owned by another task', 'Recommendation: add lib/\nOwned paths needed: lib/', False),
            ('last attempt', 'Recommendation: yes\nOwned paths needed: lib/', False),
            ('disabled', 'Recommendation: yes\nOwned paths needed: lib/', False),
        ]
        for name, question, answered in cases:
            with self.subTest(name=name):
                self.sup.cfg.answer_worker_questions = name != 'disabled'
                self.sup.upd('T2', owned_paths=['lib/'] if name == 'owned by another task' else ['src/'])
                before = self.sup.db.execute('SELECT MAX(id) FROM events').fetchone()[0]
                summary = ('Disable ownership enforcement in tools/autopilot.py' if name == 'safety summary' else
                           'Extend ownership to lib/.' if name == 'owned summary' else None)
                task = self.worker_question(question, attempt=self.sup.cfg.max_attempts if name == 'last attempt' else 1,
                                            summary=summary)
                messages = [r[0] for r in self.sup.db.execute('SELECT message FROM events WHERE id>?', (before,))]
                if not answered:
                    self.assertEqual((task['state'], task['owned_paths'], task['acceptance']),
                                     ('blocked', ['src/'], ['A meaningful behavior works.']))
                    self.assertTrue(any(m.startswith('UNBLOCK: worker question retained') for m in messages))
                    self.assertFalse(any(m.startswith('BLOCKED:') for m in messages))
                    self.assertFalse(any(m.startswith(('worker question auto-answered', 'CONFIG REQUEST:')) for m in messages))
                    continue
                self.assertEqual((task['state'], task['attempt'], task['candidate_sha']), ('queued', 1, 'c' * 40))
                self.assertFalse(any(m.startswith('BLOCKED') for m in messages))
                self.assertTrue(task['acceptance'][-1].startswith('Operator answer (%s, automatic)' % time.strftime('%Y-%m-%d')))
                self.assertIn('All other acceptance criteria and protected paths are unchanged.', task['acceptance'][-1])
                if name in ('owned', 'owned summary'):
                    self.assertEqual(task['owned_paths'], ['src/', 'lib/', 'docs/notes.md'] if name == 'owned' else ['src/', 'lib/'])
                    continue
                else:
                    self.assertEqual(task['owned_paths'], ['src/'])
                    with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
                        path, _ = self.sup.build_digest()
                    digest = path.read_text()
                    needs = digest.split('## Needs you', 1)[1].split('## Progress', 1)[0]
                    self.assertIn('T1 CONFIG REQUEST: planner.brief: append "Read reports/latest.json."', needs)
                    self.assertIn('- Auto-answered T1: worker question auto-answered', digest)

    def test_worker_question_notification_keeps_the_whole_answer_command(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'harness'))
        import continuous
        raw = json.loads(self.config.read_text())
        raw['mac_notifications'] = True
        self.config.write_text(json.dumps(raw))
        self.sup.close()
        self.sup = continuous.ContinuousSupervisor(self.config)
        self.sup.init()
        self.sup.cfg.answer_worker_questions = False
        home = Path('/Users/operator')
        self.sup.cfg.path = home / 'game-project/autopilot/config.json'
        script = home / 'Library/Application Support/Autopilot/current/harness/autopilot.py'
        command = ("python3 ~/'Library/Application Support/Autopilot/current/harness/autopilot.py' "
                   "--config ~/game-project/autopilot/config.json answer T1 --accept-recommendation")
        with patch.object(continuous.core, '__file__', str(script)), patch.object(continuous.core.Path, 'home', return_value=home):
            question = ('Can T1 also change lib/helper.py so the parser compiles?\n'
                        'Recommendation: yes, move the parser there\nOwned paths needed: lib/helper.py')
            self.worker_question(question)
            self.assertFalse(self.sup.db.execute("SELECT 1 FROM settings WHERE key LIKE 'notice_pending:%'").fetchone())
            self.sup.announce_worker_question('T1', question)
        notices = [r[0] for r in self.sup.db.execute("SELECT value FROM settings WHERE key LIKE 'notice_pending:%'")]
        self.assertEqual(len(notices), 1)
        self.assertLessEqual(len(notices[0]), 200)
        self.assertTrue(notices[0].startswith('T1: BLOCKED: ' + command))
        self.assertLessEqual(len('SPLIT-H028-2: BLOCKED: ' + command.replace('T1', 'SPLIT-H028-2')), 200)
