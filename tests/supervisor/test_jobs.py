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


class JobsTests(SupervisorCase):
    def test_blocked_and_superseded_live_jobs_finish_orphaned(self):
        self.sup.upd('T2', depends_on=[])
        for command in ('block', 'supersede'):
            for kind in ('build', 'review'):
                with self.subTest(command=command, kind=kind):
                    job, directory = self.job(kind=kind)
                    self.sup.operator_task(command, 'T1', 'operator decision', ['T2'])
                    with patch.object(self.sup, 'finish_build') as build, patch.object(self.sup, 'finish_review') as review:
                        self.sup.reconcile_jobs()
                    build.assert_not_called()
                    review.assert_not_called()
                    self.assertEqual(self.sup.job_row(job['id'])['state'], 'orphaned')
                    self.assertTrue(directory.exists())
                    self.assertTrue(self.work.exists())

    def test_operator_block_during_result_validation_keeps_the_job_orphaned(self):
        for kind in ('build', 'review'):
            with self.subTest(kind=kind):
                job, directory = self.job(kind=kind)
                sha = 'a' * 40
                operator = runner.Supervisor(self.config).open_db()
                def intervene(*args, **kwargs):
                    operator.operator_task('block', 'T1', 'inspect result')
                    return (True, None, None, {'sha': sha, 'checks': []}) if kind == 'build' else sha
                review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'Approved', 'checks': [], 'findings': []}
                if kind == 'review':
                    self.sup.job_upd(job['id'], outcome={'kind': 'ok', 'result': review})
                    runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
                try:
                    with patch.object(self.sup, 'validate_and_commit', side_effect=intervene), \
                            patch.object(self.sup, 'git', side_effect=intervene), \
                            patch.object(self.sup, 'tree_status', return_value=''), \
                            patch.object(self.sup, 'guard_finish') as cleanup:
                        self.sup.reconcile_jobs()
                    self.assertEqual(self.sup.task('T1')['state'], 'blocked')
                    self.assertEqual(self.sup.task('T1')['question'], 'inspect result')
                    self.assertEqual(self.sup.job_row(job['id'])['state'], 'orphaned')
                    cleanup.assert_not_called()
                finally:
                    operator.close()

    def test_repeated_commit_processing_error_blocks_on_second_occurrence(self):
        job, directory = self.job()
        self.sup.upd('T1', base_sha='a' * 40)
        error = 'git commit --quiet --no-verify failed (1): On branch autopilot/t1-b1\nno changes added to commit'
        def git(cwd, *args, **kwargs):
            if args[0] == 'commit':
                raise runner.SupervisorError(error)
            return 'a' * 40 if args[0] == 'rev-parse' else ''
        with patch.object(self.sup, 'git', side_effect=git),\
                patch.object(self.sup, 'tree_status', return_value=' M src/file.py'),\
                patch.object(self.sup, 'changed_paths', return_value=['src/file.py']),\
                patch.object(self.sup, 'required_check_violation', return_value=None),\
                patch.object(self.sup, 'run_checks', return_value=(True, [])):
            self.sup.reconcile_jobs()
            self.assertEqual(self.sup.task('T1')['state'], 'building')
            self.sup.reconcile_jobs()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'blocked')
        self.assertTrue(task['question'].startswith('HARNESS BUG:'))
        self.assertIn(json.dumps(runner.normalize_failure_detail(error)), task['question'])
        self.assertIn('no changes added to commit', task['question'])
        self.assertEqual(task['attempt'], 1)
        self.assertEqual([f['counted'] for f in task['failures']], [False, False])
        self.assertEqual(self.sup.job_row(job['id'])['process_errors'], 2)
        self.assertEqual(self.sup.job_row(job['id'])['state'], 'uncertain')
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, summary = self.sup.build_digest()
        needs = path.read_text().split('## Needs you', 1)[1].split('## Progress', 1)[0]
        self.assertIn('T1: HARNESS BUG:', needs)
        self.assertTrue((directory / 'precommit.json').exists())

    def test_repeated_processing_error_does_not_release_a_running_job(self):
        job, directory = self.job(state='running')
        with patch.object(self.sup, 'reconcile_job', side_effect=OSError('could not inspect process')):
            self.sup.reconcile_jobs()
            self.sup.reconcile_jobs()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertEqual(self.sup.job_row(job['id'])['state'], 'running')
        self.assertIsNone(self.sup.job_row(job['id'])['finished_at'])
        self.assertEqual(len(self.sup.live_jobs()), 1)

    def test_counted_and_uncounted_identical_failures_block_and_event_survives_restart(self):
        self.sup.upd('T1', attempt=1)
        self.sup.fail_build(self.sup.task('T1'), 'checks_failed', 'Cannot write /tmp/first at 12')
        self.sup.fail_build(self.sup.task('T1'), 'checks_failed', 'Cannot write /tmp/second at 99', counted=False)
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        self.sup.resume(task_id='T1')
        self.sup.fail_build(self.sup.task('T1'), 'checks_failed', 'Cannot write /tmp/third at 3')
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        events = self.sup.db.execute("SELECT message FROM events WHERE task_id='T1' AND message LIKE 'HARNESS BUG:%'").fetchall()
        self.assertEqual(len(events), 1)

    def test_failure_kind_or_detail_change_breaks_the_consecutive_match(self):
        for failures in [ [('checks_failed', 'index locked'), ('empty_patch', 'index locked')],
                          [('checks_failed', 'index locked'), ('checks_failed', 'disk full')],
                          [('checks_failed', 'index locked'), ('empty_patch', 'empty'), ('checks_failed', 'index locked')]]:
            with self.subTest(failures=failures):
                self.sup.upd('T1', failures=[], state='building', attempt=1)
                for kind, detail in failures:
                    self.sup.fail_build(self.sup.task('T1'), kind, detail)
                self.assertEqual(self.sup.task('T1')['state'], 'queued')
                self.assertIsNone(self.sup.task('T1')['question'])

    def test_capacity_release_failure_does_not_repeat_a_completed_review(self):
        sha = 'a' * 40
        review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'Approved', 'checks': [],
                  'findings': [{'severity': 'minor', 'file': 'src/file.py', 'detail': 'Bound the speed'}]}
        job, directory = self.job(kind='review', outcome={'kind': 'ok', 'result': review})
        runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
        with patch.object(self.sup, 'git', return_value=sha), patch.object(self.sup, 'tree_status', return_value=''), \
                patch.object(self.sup, 'guard_finish') as finish, \
                patch.object(self.sup.capacity, 'release', side_effect=runner.capacity.CapacityError('lock busy')) as release:
            self.sup.reconcile_jobs()
            self.sup.reconcile_jobs()
        release.assert_called_once_with(str(directory))
        finish.assert_called_once()
        self.assertEqual(self.sup.job_row(job['id'])['state'], 'finished')
        self.assertEqual(self.sup.task('T1')['state'], 'approved')
        self.assertEqual(self.sup.task('T1')['review_attempt'], 1)
        self.assertEqual([row['detail'] for row in self.sup.open_followups()], ['Bound the speed'])
        self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE '%approved exact SHA%'").fetchone()[0], 1)

    def test_failed_checks_prevent_a_candidate_commit(self):
        with patch.object(self.sup, 'git', side_effect=lambda cwd, *args, **kwargs:
                          'a' * 40 if args[0] == 'rev-parse' else '') as git_commands,\
                patch.object(self.sup, 'tree_status', return_value=' M src/file.py'),\
                patch.object(self.sup, 'changed_paths', return_value=['src/file.py']),\
                patch.object(self.sup, 'required_check_violation', return_value=None),\
                patch.object(self.sup, 'run_checks', return_value=(False, [{'rc': 1}])):
            self.sup.upd('T1', build_worktree=str(self.work), base_sha='a' * 40)
            result = self.sup.validate_and_commit(self.sup.task('T1'), self.sup.state_dir / 'jobs', 1)
        self.assertFalse(result[0])
        self.assertEqual(result[1], 'checks_failed')
        self.assertFalse(any(call.args[1] == 'commit' for call in git_commands.call_args_list))

    def test_claude_output_formats_and_terminal_error_are_checked(self):
        job, directory = self.job()
        job['provider'] = 'claude'
        runner.write_json(directory / 'provider_exit.json', {'returncode': 0})
        event = {'type': 'result', 'is_error': False, 'subtype': 'success', 'structured_output': build_result()}
        assistant = {'type': 'assistant', 'structured_output': build_result()}
        for text in [json.dumps(event), json.dumps([assistant, event]), json.dumps(assistant) + '\n' + json.dumps(event)]:
            (directory / 'stdout.log').write_text(text)
            self.assertEqual(self.sup.parse_output(job, directory)['kind'], 'ok')
        event['is_error'] = True
        event['subtype'] = 'error_during_execution'
        (directory / 'stdout.log').write_text(json.dumps([event]))
        self.assertNotEqual(self.sup.parse_output(job, directory)['kind'], 'ok')
        (directory / 'stdout.log').write_text(json.dumps(assistant))
        self.assertNotEqual(self.sup.parse_output(job, directory)['kind'], 'ok')

    def test_oauth_capacity_message_is_not_a_login_failure(self):
        job, directory = self.job()
        runner.write_json(directory / 'provider_exit.json', {'returncode': 1})
        (directory / 'stdout.log').write_text(json.dumps({'type': 'error', 'message': 'OAuth weekly usage limit reached'}))
        self.assertEqual(self.sup.parse_output(job, directory)['kind'], 'rate_limit')

    def test_model_at_capacity_is_a_rate_limit_not_a_counted_failure(self):
        job, directory = self.job()
        runner.write_json(directory / 'provider_exit.json', {'returncode': 1})
        (directory / 'stdout.log').write_text(json.dumps({'type': 'error', 'message': 'Reconnecting... 2/5 (Selected model is at capacity. Please try a different model.)'}))
        self.assertEqual(self.sup.parse_output(job, directory)['kind'], 'rate_limit')

    def test_codex_stream_failure_invalidates_a_final_result(self):
        job, directory = self.job()
        runner.write_json(directory / 'provider_exit.json', {'returncode': 0})
        runner.write_json(directory / 'result.json', build_result())
        (directory / 'stdout.log').write_text(json.dumps({'type': 'turn.failed', 'error': {'message': 'A real failure'}}))
        self.assertNotEqual(self.sup.parse_output(job, directory)['kind'], 'ok')

    def test_host_app_launch_is_recorded_without_failing_the_job(self):
        job, directory = self.job(state='running')
        self.sup.job_upd(job['id'], pid=111, proc_start='outer', started_at=runner.now())
        runner.write_json(directory / 'launched.json', {'pid': 222, 'start': 'inner'})
        runner.write_json(directory / 'provider_exit.json', {'returncode': 0})
        runner.write_json(directory / 'result.json', build_result())
        command = ("/bin/zsh -lc \"'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' --headless=new "
                   "--remote-debugging-port=9286 --user-data-dir=/tmp/f003-review.hgunqD/chrome-profile about:blank\"")
        (directory / 'stdout.log').write_text(json.dumps({'type': 'item.completed', 'item': {
            'type': 'command_execution', 'command': command, 'aggregated_output': '', 'exit_code': 134}}) + '\n')
        with patch.object(self.sup, 'job_running', return_value=None), patch.object(self.sup, 'process_completion') as done:
            self.sup.reconcile_jobs()
        done.assert_called_once()
        row = self.sup.job_row(job['id'])
        self.assertEqual((row['state'], json.loads(row['outcome'])['kind']), ('completing', 'ok'))
        followups = self.sup.open_followups()
        self.assertEqual([f['severity'] for f in followups], ['host_app'])
        self.assertIn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', followups[0]['detail'])
        self.assertIn('chrome-headless-shell', followups[0]['detail'])
        events = [r['message'] for r in self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'host_app finding:%'")]
        self.assertEqual(len(events), 1)

    def test_unrunnable_check_tool_does_not_consume_a_build_attempt(self):
        missing = [{'command': 'npm ci', 'rc': 127, 'tail': "No such file or directory: 'npm'"}]
        for tools, kind, attempt in [(['football-missing-tool'], 'environment', 0), ([sys.executable], 'checks_failed', 1)]:
            with self.subTest(kind=kind):
                self.sup._toolchain = None
                self.sup.upd('T1', attempt=0, failures=[])
                self.job()
                self.sup.upd('T1', base_sha='a' * 40)
                with patch.object(self.sup, 'required_tools', return_value=tools),\
                        patch.object(self.sup, 'git', side_effect=lambda cwd, *args, **kwargs:
                                     'a' * 40 if args[0] == 'rev-parse' else ''),\
                        patch.object(self.sup, 'tree_status', return_value=' M src/file.py'),\
                        patch.object(self.sup, 'changed_paths', return_value=['src/file.py']),\
                        patch.object(self.sup, 'required_check_violation', return_value=None),\
                        patch.object(self.sup, 'run_checks', return_value=(False, missing)):
                    self.sup.reconcile_jobs()
                task = self.sup.task('T1')
                self.assertEqual(task['state'], 'queued')
                self.assertEqual(task['attempt'], attempt)
                self.assertEqual(task['failures'][-1]['kind'], kind)

    def test_overdue_job_is_killed_then_requeued_without_using_an_attempt(self):
        job, directory = self.job(state='running')
        self.sup.job_upd(job['id'], pid=111, proc_start='outer', started_at=runner.now() - 99999)
        runner.write_json(directory / 'launched.json', {'pid': 222, 'start': 'inner'})
        signals = []
        with patch.object(self.sup, 'job_running', side_effect=['provider', None]),\
                patch.object(self.sup, 'signal_job', side_effect=lambda job, jd, sig: signals.append(sig) or ['provider:222']):
            self.sup.reconcile_jobs()
            self.assertEqual(signals, [runner.signal.SIGTERM])
            self.assertEqual(self.sup.task('T1')['state'], 'building')
            self.sup.reconcile_jobs()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'queued')
        self.assertEqual(task['attempt'], 0)
        self.assertEqual(task['failures'][-1]['kind'], 'timeout')

    def test_busy_jobs_are_not_flagged_as_stalled(self):
        job, directory = self.live_claude_job(idle_seconds=60)
        with patch.object(self.sup, 'maybe_digest'):
            self.sup.health_tick()
        self.assertNotIn('stall:%d' % job['id'], self.sup.health_alerts())
        self.assertIn('session.jsonl', self.sup.status_data()['live_jobs'][0]['activity_evidence'])
        stale = runner.now() - 2900
        os.utime(self.root / 'claude-projects' / next(iter(os.listdir(self.root / 'claude-projects'))) / 'session.jsonl', (stale, stale))
        self.sample(10.0)
        self.assertEqual(self.sup.job_row(job['id'])['activity_cpu'], 12.5)
        self.assertTrue(self.sup.stalled(self.sup.job_row(job['id']), self.sup.cfg.stall_alert))
        self.sample(20.0)
        row = self.sup.job_row(job['id'])
        self.assertEqual(row['activity_cpu'], 22.5)
        self.assertIsNone(self.sup.stalled(row, self.sup.cfg.stall_alert))
        self.assertIn('process cpu 22.5s', self.sup.job_activity(row)['evidence'])
        self.sup.job_upd(job['id'], provider='codex', activity_cpu=None, activity_at=None)
        (directory / 'stdout.log').write_text('{"type":"item.completed"}\n')
        self.assertIsNone(self.sup.stalled(self.sup.job_row(job['id']), self.sup.cfg.stall_alert))

    def test_stall_kill_is_disabled_by_default_and_uses_the_timeout_path_when_enabled(self):
        job, directory = self.live_claude_job(idle_seconds=2900)
        self.assertEqual(self.sup.cfg.stall_kill, 0)
        with patch.object(self.sup, 'signal_job', return_value=['wrapper:111']) as signal_job:
            self.sup.enforce_timeout(job, self.sup.task('T1'), directory)
            signal_job.assert_not_called()
            self.assertFalse((directory / 'timeout.json').exists())
            self.sup.cfg.stall_kill = 2400
            self.sup.enforce_timeout(job, self.sup.task('T1'), directory)
        self.assertEqual(signal_job.call_args.args[2], signal.SIGTERM)
        marker = runner.read_json(directory / 'timeout.json')
        self.assertEqual((marker['reason'], marker['limit_seconds']), ('stall', 2400))
        self.assertNotIn('TRANSCRIPT-SECRET', json.dumps(marker))
        runner.write_json(directory / 'launched.json', {'pid': 1})
        outcome = self.sup.collect_outcome(job, directory)
        self.assertEqual(outcome['kind'], 'timeout')
        self.assertIn('without provider activity', outcome['error'])
        self.sup.job_upd(job['id'], state='completing', outcome=outcome)
        with patch.object(self.sup, 'guard_finish'):
            self.sup.process_completion(self.sup.job_row(job['id']), self.sup.task('T1'), directory)
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['review_attempt']), ('review_pending', 0))
        self.assertEqual(task['failures'][-1]['kind'], 'timeout')
        self.assertFalse(task['failures'][-1]['counted'])

    def test_repair_prompt_lists_finding_ids_and_missing_responses_are_uncounted_then_block(self):
        git, base, previous = self.repair_task()
        job = self.launch_repair()
        prompt = (Path(job['job_dir']) / 'prompt.txt').read_text()
        for text in ('R9-F1 [major] src/state.py:8 (criterion 1)', 'smallest change', 'No unrelated refactors',
                     'finding_responses [{id, action fixed|disputed|cannot_in_environment, evidence}]'):
            self.assertIn(text, prompt)
        self.assertEqual(runner.read_json(Path(job['job_dir']) / 'repair_context.json'),
                         {'ids': ['R9-F1'], 'previous': previous})
        (self.work / 'src/state.py').write_text('VALUE = 3\n')
        task = self.finish_repair(job, [])
        self.assertEqual((task['state'], task['attempt'], task['failures'][-1]['kind']), ('queued', 1, 'invalid_build'))
        self.assertIn('missing R9-F1', task['failures'][-1]['detail'])
        self.assertEqual(git('rev-parse', 'HEAD'), previous)
        self.assertEqual((self.work / 'src/state.py').read_text(), 'VALUE = 3\n')
        job = self.launch_repair()
        task = self.finish_repair(job, [{'id': 'R9-F1', 'action': 'fixed', 'evidence': ''},
                                        {'id': 'R1-F7', 'action': 'fixed', 'evidence': 'Unlisted.'}])
        self.assertEqual((task['state'], task['attempt'], task['candidate_sha']), ('blocked', 1, previous))
        self.assertIn('unknown R1-F7', task['failures'][-1]['detail'])
        self.assertIn('invalid finding_responses again', task['question'])

    def test_repair_output_omitting_or_malforming_finding_responses_gets_the_uncounted_retry(self):
        git, base, previous = self.repair_task()
        job = self.launch_repair()
        directory = Path(job['job_dir'])
        (self.work / 'src/state.py').write_text('VALUE = 3\n')
        omitted = build_result()
        del omitted['finding_responses']
        malformed = dict(build_result(), finding_responses=[{'id': 'R9-F1', 'action': 'ignored', 'evidence': 'No.'}])
        for result in (omitted, malformed):
            runner.write_json(directory / 'provider_exit.json', {'returncode': 0})
            runner.write_json(directory / 'result.json', result)
            (directory / 'stdout.log').write_text(json.dumps(
                {'type': 'result', 'is_error': False, 'subtype': 'success', 'structured_output': result}))
            self.assertEqual(self.sup.parse_output(job, directory)['kind'], 'invalid_responses')
        broken = dict(omitted, status='finished')
        runner.write_json(directory / 'result.json', broken)
        (directory / 'stdout.log').write_text(json.dumps(
            {'type': 'result', 'is_error': False, 'subtype': 'success', 'structured_output': broken}))
        self.assertEqual(self.sup.parse_output(job, directory)['kind'], 'error')
        runner.write_json(directory / 'result.json', omitted)
        (directory / 'stdout.log').write_text(json.dumps(
            {'type': 'result', 'is_error': False, 'subtype': 'success', 'structured_output': omitted}))
        self.sup.job_upd(job['id'], state='completing', outcome=self.sup.parse_output(job, directory))
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            self.sup.reconcile_jobs()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['failures'][-1]['kind']), ('queued', 1, 'invalid_build'))
        self.assertIn('missing finding_responses', task['failures'][-1]['detail'])
        self.assertEqual(git('rev-parse', 'HEAD'), previous)

    def test_escalated_rejection_stays_in_the_question_after_a_rebuild_and_restart(self):
        self.reject('claude', [{'severity': 'major', 'file': 'src/a.py', 'detail': 'Original approach is wrong'},
                               {'severity': 'major', 'file': 'src/a.py', 'detail': 'Second original defect'}])
        newer = {'severity': 'blocking', 'file': 'src/d.py', 'detail': 'Escalated build drops the save slot'}
        task = self.reject('codex', [newer], attempt=1)
        self.assertEqual((task['state'], task['provider']), ('queued', 'claude'))
        job, _ = self.job()
        self.sup.job_upd(job['id'], provider='claude')
        with patch.object(self.sup, 'validate_and_commit', return_value=(True, None, None, {'sha': 'a' * 40, 'checks': []})):
            self.sup.finish_build(self.sup.job_row(job['id']), self.sup.task('T1'), {'kind': 'ok', 'result': build_result()})
        self.assertEqual((self.sup.task('T1')['state'], self.sup.task('T1')['findings']), ('review_pending', []))
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        sha = 'a' * 40
        for n, (head, status) in enumerate((('b' * 40, ''), (sha, 'M src/d.py')), start=self.sup.cfg.max_attempts - 1):
            job, directory = self.job(kind='review')
            self.sup.job_upd(job['id'], provider='codex')
            self.sup.upd('T1', review_attempt=n)
            runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
            review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'ok', 'findings': [], 'checks': [], 'lessons': []}
            with patch.object(self.sup, 'git', return_value=head), patch.object(self.sup, 'tree_status', return_value=status),\
                    patch.object(self.sup, 'guard_finish'):
                self.sup.finish_review(self.sup.job_row(job['id']), self.sup.task('T1'), {'kind': 'ok', 'result': review},
                                       directory)
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'blocked')
        self.assertIn('No valid independent review', task['question'])
        self.assertIn('after escalation from codex to claude', task['question'])
        self.assertIn(newer['detail'], task['question'])
        self.assertEqual(len(self.escalation_events()), 1)

    def test_harness_bug_after_escalation_keeps_prefix_and_lists_unresolved_findings(self):
        self.reject('claude', [{'severity': 'major', 'file': 'src/a.py', 'detail': 'Original approach is wrong'},
                               {'severity': 'major', 'file': 'src/a.py', 'detail': 'Second original defect'}])
        newer = {'severity': 'blocking', 'file': 'src/d.py', 'detail': 'Escalated build drops the save slot'}
        self.reject('codex', [newer], attempt=1)
        job, _ = self.job()
        self.sup.job_upd(job['id'], provider='claude')
        with patch.object(self.sup, 'validate_and_commit', return_value=(True, None, None, {'sha': 'a' * 40, 'checks': []})):
            self.sup.finish_build(self.sup.job_row(job['id']), self.sup.task('T1'), {'kind': 'ok', 'result': build_result()})
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        sha = 'a' * 40
        for _ in range(2):
            job, directory = self.job(kind='review')
            self.sup.job_upd(job['id'], provider='codex')
            runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
            review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'ok', 'findings': [], 'checks': [], 'lessons': []}
            with patch.object(self.sup, 'git', return_value='b' * 40), patch.object(self.sup, 'tree_status', return_value=''),\
                    patch.object(self.sup, 'guard_finish'):
                self.sup.finish_review(self.sup.job_row(job['id']), self.sup.task('T1'), {'kind': 'ok', 'result': review},
                                       directory)
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'blocked')
        self.assertTrue(task['question'].startswith('HARNESS BUG:'))
        self.assertIn('after escalation from codex to claude', task['question'])
        self.assertIn(newer['detail'], task['question'])
        self.assertEqual(task['escalation']['outcome'], 'blocked')
        self.assertEqual([q['task'] for q in self.sup.status_data()['questions']], ['T1'])
        events = self.sup.db.execute("SELECT message FROM events WHERE task_id='T1' AND message LIKE 'HARNESS BUG:%'").fetchall()
        self.assertEqual(len(events), 1)
        self.assertIn(newer['detail'], events[0][0])
        self.assertEqual(len(self.escalation_events()), 1)
