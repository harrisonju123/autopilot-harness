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


class MainSyncTests(SupervisorCase):
    def test_declared_checkpoint_refresh_records_pending_scope_and_requires_build_declaration(self):
        base, candidate, main = self.repair_repo()
        self.sup.cfg.ownership_mode = 'declared'
        path = 'snapshots/generated.json'
        (self.work / path).parent.mkdir()
        (self.work / path).write_text('{"regenerated": true}\n')
        self.repair_git(self.work, 'add', path)
        self.repair_git(self.work, 'commit', '-m', 'operator checkpoint')
        checkpoint = self.repair_git(self.work, 'rev-parse', 'HEAD')
        self.assertTrue(self.sup.refresh_build_base(self.sup.task('T1'), main))
        task = self.sup.task('T1')
        merged = task['candidate_sha']
        self.assertEqual((task['state'], task['base_sha'], task['owned_paths'], task['scope_extensions']),
                         ('queued', main, ['src/'], []))
        self.assertEqual(self.repair_git(self.work, 'show', '-s', '--format=%P', merged).split(), [checkpoint, main])
        self.assertIsNone(task['approved_sha'])
        self.assertEqual(self.sup.pending_scope_extensions(task), [path])
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.cfg.ownership_mode = 'declared'
        task = self.sup.task('T1')
        self.assertEqual(self.sup.pending_scope_extensions(task), [path])
        prompt = self.sup.build_prompt(task)
        self.assertIn('Pending scope extensions', prompt)
        self.assertIn(path, prompt)
        self.assertIn('checkpointed edits already in HEAD', prompt)
        job, directory = self.job()
        self.sup.upd('T1', candidate_sha=merged)
        runner.write_json(directory / 'schema.json', runner.DECLARED_BUILD_SCHEMA)
        with patch.object(self.sup, 'run_checks') as checks:
            ok, kind, detail, info = self.sup.validate_and_commit(self.sup.task('T1'), directory, job['id'])
        checks.assert_not_called()
        self.assertFalse(ok)
        self.assertEqual(kind, 'undeclared_scope')
        self.assertIn(path, detail)
        self.assertEqual(self.sup.pending_scope_extensions(task), [path])
        result = dict(build_result(), scope_extensions=[{'path': path, 'reason': 'Regenerated scenario baseline.'}])
        with patch.object(self.sup, 'run_checks', return_value=(True, [])) as checks:
            self.sup.finish_build(job, self.sup.task('T1'), {'kind': 'ok', 'result': result})
        checks.assert_called_once()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['candidate_sha'], task['owned_paths']),
                         ('review_pending', merged, ['src/', path]))
        self.assertEqual([(e['path'], e['reason'], e['job']) for e in task['scope_extensions']],
                         [(path, 'Regenerated scenario baseline.', job['id'])])
        self.assertEqual(self.sup.pending_scope_extensions(task), [])
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), merged)

    def test_declared_main_sync_queues_checkpointed_extensions_before_review(self):
        base, candidate, main = self.repair_repo()
        self.sup.cfg.ownership_mode = 'declared'
        path = 'snapshot.json'
        (self.work / path).write_text('{}\n')
        self.repair_git(self.work, 'add', path)
        self.repair_git(self.work, 'commit', '-m', 'operator checkpoint')
        checkpoint = self.repair_git(self.work, 'rev-parse', 'HEAD')
        self.sup.fetch()
        self.sup.upd('T1', state='review_pending', findings=[])
        self.sup.sync_task_trees()
        self.drain_main_sync()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha'], task['owned_paths']), ('queued', main, ['src/']))
        self.assertEqual(self.sup.pending_scope_extensions(task), [path])
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD^1'), checkpoint)
        self.assertFalse(self.sup.main_sync_pending(task))
        self.sup.block(task, 'Operator inspection')
        self.sup.resume(task_id='T1')
        with patch.object(self.sup, 'new_tree') as new_tree:
            self.sup.launch_review(self.sup.task('T1'), 'claude')
        new_tree.assert_not_called()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertEqual(self.sup.pending_scope_extensions(task), [path])
        self.assertFalse(self.sup.response_only(self.sup.task('T1'), {'previous': task['candidate_sha']}, {
            'finding_responses': [{'id': 'R1-F1', 'action': 'disputed', 'evidence': 'Already correct.'}]}))

    def test_refresh_and_main_sync_keep_strict_protected_and_declared_refusals(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        (self.work / 'snapshot.json').write_text('{}\n')
        self.repair_git(self.work, 'add', 'snapshot.json')
        self.repair_git(self.work, 'commit', '-m', 'checkpoint outside ownership')
        checkpoint = self.repair_git(self.work, 'rev-parse', 'HEAD')
        for background in (False, True):
            for mode, refusal in (('strict', 'outside owned paths'), ('declared', 'protected path'),
                                  ('declared', 'the project config'), ('declared', 'owned by unfinished task'),
                                  ('declared', 'symlinks are not accepted')):
                with self.subTest(background=background, mode=mode, refusal=refusal):
                    self.sup.cfg.ownership_mode = mode
                    self.sup.cfg.protected = ['tools/autopilot.py'] + (['snapshot.json'] if refusal == 'protected path' else [])
                    self.sup.cfg.tasks_file = self.sup.cfg.repo / 'snapshot.json' if refusal == 'the project config' else self.root / 'tasks.json'
                    self.sup.upd('T2', owned_paths=['snapshot.json'] if refusal == 'owned by unfinished task' else ['src/'])
                    self.repair_git(self.work, 'reset', '--hard', checkpoint)
                    if refusal == 'symlinks are not accepted':
                        (self.work / 'snapshot.json').unlink()
                        (self.work / 'snapshot.json').symlink_to('src/value.py')
                        self.repair_git(self.work, 'add', 'snapshot.json')
                        self.repair_git(self.work, 'commit', '-m', 'checkpoint symlink')
                    head = self.repair_git(self.work, 'rev-parse', 'HEAD')
                    self.sup.upd('T1', state='queued', base_sha=base, candidate_sha=candidate, question=None)
                    self.assertFalse(self.sup.refresh_build_base(self.sup.task('T1'), main, background=background))
                    task = self.sup.task('T1')
                    self.assertEqual((task['state'], task['base_sha'], task['candidate_sha']), ('blocked', base, candidate))
                    self.assertIn(refusal, task['question'])
                    self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), head)
                    self.assertIsNone(self.sup.active_check('T1'))
                    self.assertFalse(self.sup.setting('build_refresh:T1'))
                    self.assertEqual(self.sup.pending_scope_extensions(task), [])

    def approved_trees(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.sup.db.execute("INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state) "
                            "VALUES ('T3',3,'Third task','codex','[]','[\"src/\"]','[]','queued')")
        self.sup.db.commit()
        for tid, approval in (('T1', 200), ('T2', 300), ('T3', 100)):
            tree = self.work if tid == 'T1' else self.root / tid
            if tid != 'T1':
                self.repair_git(self.sup.cfg.repo, 'worktree', 'add', '--detach', str(tree), candidate)
            self.sup.upd(tid, state='approved', depends_on=[], approved_at=approval, base_sha=base,
                         candidate_sha=candidate, reviewed_sha=candidate, approved_sha=candidate,
                         build_worktree=str(tree), findings=[], last_review_result={
                             'verdict': 'approve', 'reviewed_sha': candidate})
        self.sup.cfg.max_check_jobs = 2
        self.sup.cfg.checks = [[sys.executable, '-c', 'pass']]
        return base, candidate, main

    def settle_syncs(self):
        deadline = time.monotonic() + WAIT
        while self.sup.running_checks() or any(self.sup.main_sync_pending(task) for task in self.sup.tasks()):
            self.sup.reconcile_checks()
            self.sup.sync_task_trees()
            if time.monotonic() >= deadline:
                self.fail('merge-order main sync did not finish')
            time.sleep(0.02)

    def test_only_lease_holder_and_oldest_approval_sync_and_waiting_health_is_suppressed(self):
        base, candidate, main = self.approved_trees()
        self.sup.grant_integration_lease(self.sup.task('T2'), 2)
        self.assertIsNone(self.sup.active_lease())
        self.assertEqual(self.sup.integration_lease_status()['pause_reason'], 'passing integration check pending')
        self.sup.cfg.main_behind_alert = 1
        findings = self.sup.health_findings()
        self.assertNotIn('behind:T1', findings)
        self.assertIn('behind:T2', findings)
        self.assertIn('behind:T3', findings)
        status = {task['id']: task for task in self.sup.status_data()['tasks']}
        self.assertEqual([status[tid]['merge_order_position'] for tid in ('T2', 'T3', 'T1')], [1, 2, 3])
        self.assertTrue(status['T1']['main_sync_deferred'])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.sup.print_status()
        self.assertIn('merge order T1: 3; main sync waits for front', output.getvalue())
        self.sup.sync_task_trees()
        self.settle_syncs()
        checked = {row[0] for row in self.sup.db.execute("SELECT task_id FROM checks WHERE kind='main_sync_checks'")}
        self.assertEqual(checked, {'T2', 'T3'})
        self.assertEqual([self.sup.task(tid)['base_sha'] for tid in ('T2', 'T3')], [main, main])
        waiting = self.sup.task('T1')
        self.assertEqual((waiting['state'], waiting['base_sha'], waiting['approved_sha']), ('approved', base, candidate))
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
        self.assertEqual([task['id'] for task in self.sup.merge_order()], ['T2', 'T3', 'T1'])
        self.sup.upd('T2', state='done')
        self.sup.settle_integration_lease()
        (self.sup.cfg.repo / 'tools/autopilot.py').write_text('MAIN = 3\n')
        self.repair_git(self.sup.cfg.repo, 'commit', '-am', 'lease holder merged')
        latest = self.sup.fetch()
        self.sup.sync_task_trees()
        self.settle_syncs()
        self.assertEqual(self.sup.task('T3')['base_sha'], latest)
        self.assertEqual(self.sup.integration_lease_status()['task'], 'T3')
        self.assertIsNone(self.sup.active_check('T1'))
        self.assertEqual(self.sup.task('T1')['base_sha'], latest)
        self.assertEqual(self.sup.task('T1')['approved_sha'], self.sup.task('T1')['candidate_sha'])
        self.sup.upd('T3', state='done')
        (self.sup.cfg.repo / 'tools/autopilot.py').write_text('MAIN = 4\n')
        self.repair_git(self.sup.cfg.repo, 'commit', '-am', 'next task merged')
        latest = self.sup.fetch()
        self.assertIn('behind:T1', self.sup.health_findings())
        self.sup.sync_task_trees()
        self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
        self.settle_syncs()
        self.assertEqual(self.sup.task('T1')['base_sha'], latest)
        self.assertEqual(self.sup.task('T1')['approved_sha'], self.sup.task('T1')['candidate_sha'])

    def test_without_lease_only_front_syncs_and_carried_approval_keeps_order_after_restart(self):
        base, candidate, main = self.approved_trees()
        self.sup.sync_task_trees()
        self.settle_syncs()
        self.assertEqual({row[0] for row in self.sup.db.execute("SELECT task_id FROM checks")}, {'T3'})
        self.assertGreater(self.sup.task('T3')['approved_at'], 300)
        self.assertEqual(self.sup.task('T3')['merge_order_at'], 100)
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.cfg.game_check = None
        self.assertEqual([task['id'] for task in self.sup.merge_order()], ['T3', 'T1', 'T2'])
        self.sup.upd('T3', state='done')
        self.sup.sync_task_trees()
        self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
        self.assertIsNone(self.sup.active_check('T2'))
        self.settle_syncs()

    def test_integration_cannot_start_sync_for_waiting_tasks_but_recovers_merge_requests(self):
        self.approved_trees()
        self.sup.grant_integration_lease(self.sup.task('T2'), 2)
        with patch.object(self.sup, 'integrate', return_value='checking') as integrate:
            self.sup.integrate_one()
        self.assertEqual({call.args[0]['id'] for call in integrate.call_args_list}, {'T2', 'T3'})
        self.sup.upd('T2', state='reviewing')
        self.assertIsNone(self.sup.active_lease())
        self.assertEqual([task['id'] for task in self.sup.merge_order()], ['T2', 'T3', 'T1'])
        self.assertTrue(self.sup.main_sync_deferred(self.sup.task('T1')))
        self.sup.upd('T1', state='integrating', integration_phase='merge_requested')
        with patch.object(self.sup, 'integrate', return_value='checking') as integrate:
            self.sup.integrate_one()
        self.assertIn('T1', {call.args[0]['id'] for call in integrate.call_args_list})

    def test_sync_already_started_finishes_when_task_moves_back_in_merge_order(self):
        base, candidate, main = self.approved_trees()
        self.sup.upd('T3', hold_reason='inspect')
        self.sup.sync_task_trees()
        self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
        self.sup.upd('T3', hold_reason=None)
        self.assertTrue(self.sup.main_sync_deferred(self.sup.task('T1')))
        self.settle_syncs()
        self.assertEqual(self.sup.task('T1')['base_sha'], main)
        self.assertFalse(self.sup.main_sync_pending(self.sup.task('T1')))

    def test_idle_task_trees_sync_in_short_jobs_and_preserve_workflow(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        for state in ('queued', 'review_pending', 'blocked', 'approved'):
            with self.subTest(state=state):
                self.repair_git(self.work, 'reset', '--hard', candidate)
                self.sup.upd('T1', state=state, base_sha=base, candidate_sha=candidate, reviewed_sha=candidate,
                             approved_sha=candidate if state == 'approved' else None,
                             approved_at=runner.now() - 1000,
                             question='Retain this question' if state == 'blocked' else None, findings=[],
                             last_review_result={'verdict': 'approve', 'reviewed_sha': candidate})
                self.assertEqual(self.sup.tree_distances()[0]['behind_main'], 1)
                self.sup.sync_task_trees()
                self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
                self.drain_main_sync()
                task = self.sup.task('T1')
                self.assertEqual((task['state'], task['base_sha']), (state, main))
                self.assertEqual(self.sup.tree_distances()[0]['behind_main'], 0)
                self.assertEqual(self.repair_git(self.work, 'show', '-s', '--format=%P'), candidate + ' ' + main)
                self.assertEqual(task['attempt'], 0)
                if state == 'approved':
                    self.assertEqual(task['approved_sha'], task['candidate_sha'])
                    self.assertEqual(task['last_review_result']['carried_to'][-1]['from'], candidate)
                    self.assertGreater(task['approved_at'], runner.now() - 100)
                elif state == 'blocked':
                    self.assertEqual(task['question'], 'Retain this question')
                else:
                    self.assertIsNone(task['approved_sha'])

    def test_main_sync_skips_dirty_trees_and_tasks_with_an_existing_check(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.repair_git(self.work, 'reset', '--hard', candidate)
        self.sup.upd('T1', state='queued', base_sha=base, candidate_sha=candidate, reviewed_sha=None,
                     approved_sha=None, question=None, findings=[])
        (self.work / 'tools/autopilot.py').write_text('LOCAL = 9\n')
        self.sup.sync_task_trees()
        self.assertIsNone(self.sup.active_check('T1'))
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.repair_git(self.work, 'checkout', '--', 'tools/autopilot.py')
        self.sup.db.execute("INSERT INTO checks(task_id, kind, key, job_id, state, worktree, disposable, created_at, reruns) "
                            "VALUES ('T1','integration','k',NULL,'finished',?,0,?,0)", (str(self.work), runner.now()))
        self.sup.db.commit()
        self.sup.sync_task_trees()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM checks WHERE task_id='T1'").fetchone()[0], 1)

    def test_main_sync_admission_deferral_retries_without_blocking(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        for cause in ('load', 'gate'):
            with self.subTest(cause=cause):
                self.repair_git(self.work, 'reset', '--hard', candidate)
                self.sup.upd('T1', state='approved', base_sha=base, candidate_sha=candidate,
                             reviewed_sha=candidate, approved_sha=candidate, findings=[])
                admission = (patch.object(runner.capacity.os, 'getloadavg', return_value=(1000000, 0, 0))
                             if cause == 'load' else self.sup.capacity.gate_in_progress(os.getpid()))
                with admission:
                    self.sup.sync_task_trees()
                    self.sup.sync_task_trees()
                    self.assertIsNone(self.sup.active_check('T1'))
                    self.assertEqual(self.sup.task('T1')['state'], 'approved')
                    self.assertEqual(self.sup.task('T1')['approved_sha'], candidate)
                    self.assertFalse(self.sup.main_sync_pending(self.sup.task('T1')))
                    self.assertFalse(self.sup.setting('main_sync_error:T1'))
                    self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
                self.sup.sync_task_trees()
                self.drain_main_sync()
                task = self.sup.task('T1')
                self.assertEqual((task['state'], task['base_sha']), ('approved', main))
                self.assertEqual(task['approved_sha'], task['candidate_sha'])
                self.assertEqual(task['attempt'], 0)
                status = self.sup.status_data()
                self.assertEqual(status['tasks'][0]['behind_main'], 0)
                self.assertIn('machine_admission', status)

    def test_main_sync_conflict_preserves_existing_block_and_limits(self):
        base, candidate, main = self.repair_repo(conflict=True)
        self.sup.fetch()
        for question in ('Operator decision needed', 'Reached max_attempts', 'Escalation needs inspection'):
            with self.subTest(question=question):
                self.sup.upd('T1', state='blocked', question=question, cooldown_until=123,
                             attempt=self.sup.cfg.max_attempts, integration_attempt=self.sup.cfg.max_attempts,
                             conflict=None, escalation={'outcome': 'blocked'})
                self.sup.sync_task_trees()
                self.drain_main_sync()
                task = self.sup.task('T1')
                self.assertEqual((task['state'], task['question'], task['cooldown_until']), ('blocked', question, 123))
                self.assertEqual(task['attempt'], self.sup.cfg.max_attempts)
                self.assertEqual(task['escalation'], {'outcome': 'blocked'})
                self.assertEqual(task['conflict']['files'], ['src/value.py'])
                self.assertEqual(task['conflict']['main'], main)
                self.assertNotIn('T1', [t['id'] for t in self.sup.build_candidates('codex')])
                self.assertFalse(self.sup.main_sync_pending(task))
                self.assertIsNone(self.sup.refresh_merge_head(self.work))

    def test_main_sync_cannot_carry_changed_diff_or_failed_checks(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        self.repair_git(self.work, 'commit', '-am', 'unreviewed descendant')
        self.sup.upd('T1', state='approved', findings=[])
        self.sup.sync_task_trees()
        self.drain_main_sync()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'review_pending')
        self.assertIsNone(task['approved_sha'])
        self.repair_git(self.work, 'reset', '--hard', candidate)
        self.sup.upd('T1', state='approved', base_sha=base, candidate_sha=candidate, approved_sha=candidate)
        self.sup.cfg.checks = [[sys.executable, '-c',
                               'from pathlib import Path; raise SystemExit(Path("src/value.py").read_text() == "VALUE = 2\\n")']]
        self.sup.sync_task_trees()
        with patch.object(self.sup, 'attribution_tree', return_value=str(self.sup.cfg.repo)):
            self.drain_main_sync()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'queued')
        self.assertIsNone(task['approved_sha'])
        self.assertEqual(task['check_evidence'][-1]['rc'], 1)

    def test_main_sync_attributes_failures_on_incoming_main_and_preserves_approval(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        marker = self.root / 'sync-check-runs'
        script = ('from pathlib import Path; import sys\n'
                  'candidate = Path("src/value.py").read_text() == "VALUE = 2\\n"\n'
                  'marker = Path(sys.argv[2])\n'
                  'runs = int(marker.read_text()) if marker.exists() else 0\n'
                  'if candidate: marker.write_text(str(runs + 1))\n'
                  'bad = (sys.argv[1] == "base" and Path("tools/autopilot.py").read_text() == "MAIN = 2\\n") or (candidate and runs == 0)\n'
                  'sys.exit(1 if bad else 0)\n')
        for state in ('approved', 'review_pending'):
            for mode in ('base', 'flaky'):
                with self.subTest(state=state, mode=mode):
                    marker.unlink(missing_ok=True)
                    self.repair_git(self.work, 'reset', '--hard', candidate)
                    self.sup.db.execute('DELETE FROM settings')
                    self.sup.db.commit()
                    self.sup.upd('T1', state=state, base_sha=base, candidate_sha=candidate, reviewed_sha=candidate,
                                 approved_sha=candidate if state == 'approved' else None, findings=[], failures=[],
                                 attempt=2, review_attempt=1, integration_attempt=1)
                    self.sup.cfg.checks = [[sys.executable, '-c', script, mode, str(marker)]]
                    self.sup.sync_task_trees()
                    with patch.object(self.sup, 'attribution_tree', return_value=str(self.sup.cfg.repo)) as probe:
                        self.drain_main_sync()
                    self.assertEqual(probe.call_args.args[1], main)
                    task = self.sup.task('T1')
                    self.assertEqual((task['state'], task['attempt'], task['review_attempt'], task['integration_attempt']),
                                     (state, 2, 1, 1))
                    self.assertEqual([f['kind'] for f in task['failures']], ['base_broken' if mode == 'base' else 'flaky'])
                    self.assertTrue(self.sup.is_ancestor(self.work, main, 'HEAD'))
                    if mode == 'base':
                        self.assertEqual((task['base_sha'], task['candidate_sha']), (base, candidate))
                        self.assertEqual(task['approved_sha'], candidate if state == 'approved' else None)
                        self.assertTrue(self.sup.main_sync_pending(task))
                        with patch.object(self.sup, 'finish_main_sync') as finish:
                            self.sup.sync_task_trees()
                            finish.assert_not_called()
                        self.sup.close()
                        self.sup = runner.Supervisor(self.config)
                        self.sup.open_db()
                        self.sup.cfg.checks = [[sys.executable, '-c', 'pass']]
                        self.sup.cfg.game_check = None
                        for entry in self.sup.check_ledger('broken_check:'):
                            self.sup.save_check_record('broken_check:' + entry['signature'], dict(entry, active=False))
                        self.sup.sync_task_trees()
                        self.drain_main_sync()
                        task = self.sup.task('T1')
                    else:
                        self.assertEqual(len(self.sup.check_ledger('flaky:')), 1)
                    self.assertEqual((task['state'], task['base_sha'], task['integration_attempt']), (state, main, 1))
                    self.assertEqual(task['approved_sha'], task['candidate_sha'] if state == 'approved' else None)

    def test_reviewed_dirty_tree_blocks_sync_once_without_losing_edits(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.sup.upd('T1', state='approved')
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        self.sup.sync_task_trees()
        self.sup.sync_task_trees()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'blocked')
        self.assertIn('uncommitted working changes', task['question'])
        self.assertEqual((self.work / 'src/value.py').read_text(), 'VALUE = 3\n')
        self.assertIsNone(self.sup.active_check('T1'))
        self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'BLOCKED:%'").fetchone()[0], 1)
        (self.work / 'src/value.py').write_text('VALUE = 2\n')
        self.sup.resume(task_id='T1')
        self.assertFalse(self.sup.setting('main_sync_error:T1'))
        self.sup.upd('T1', state='blocked', question='Unrelated operator question')
        self.sup.sync_task_trees()
        self.drain_main_sync()
        self.assertEqual((self.sup.task('T1')['base_sha'], self.sup.task('T1')['question']),
                         (main, 'Unrelated operator question'))

    def test_main_sync_recovers_commit_after_restart_and_respects_operator_block(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.sup.upd('T1', state='review_pending', findings=[])
        self.sup.sync_task_trees()
        with patch.object(self.sup, 'record_build_refresh', side_effect=SystemExit('restart before recording')):
            with self.assertRaises(SystemExit):
                self.drain_main_sync()
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.upd('T1', state='blocked', question='Operator block')
        self.sup.sync_task_trees()
        self.drain_main_sync()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['question'], task['base_sha']), ('blocked', 'Operator block', main))
        self.assertFalse(self.sup.setting('build_refresh:T1'))

    def test_interrupted_clean_refresh_rechecks_newest_main(self):
        base, candidate, main = self.repair_repo()
        original = self.sup.git
        def interrupt(wt, *args, **kwargs):
            result = original(wt, *args, **kwargs)
            if args[:2] == ('update-ref', 'HEAD'):
                raise SystemExit('restart after HEAD update')
            return result
        with patch.object(self.sup, 'git', side_effect=interrupt), self.assertRaises(SystemExit):
            self.sup.refresh_build_base(self.sup.task('T1'), main)
        first_merge = self.repair_git(self.work, 'rev-parse', 'HEAD')
        (self.sup.cfg.repo / 'tools/autopilot.py').write_text('MAIN = 3\n')
        self.repair_git(self.sup.cfg.repo, 'commit', '-am', 'main advanced again')
        newest = self.repair_git(self.sup.cfg.repo, 'rev-parse', 'HEAD')
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        self.assertEqual(self.sup.task('T1')['base_sha'], newest)
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD^1'), first_merge)
        self.assertTrue(self.sup.is_ancestor(self.work, newest, 'HEAD'))
        self.assertFalse(self.sup.setting('build_refresh:T1'))
