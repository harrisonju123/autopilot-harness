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


class WorkspaceTests(SupervisorCase):
    def test_done_private_scratch_cleanup_follows_bundle_export_and_preserves_canonical_data(self):
        _, _, job = self.private_repo()
        self.sup.job_upd(job['id'], state='finished')
        scratch = Path(self.sup.private_task_environment(self.sup.task('T1'))['PRIVATE_TASK_DIR'])
        (scratch / 'intermediate.pack').write_text('discard')
        (scratch / 'canonical-link').symlink_to(self.private / 'save.json')
        (scratch / 'canonical-dir').symlink_to(self.private, target_is_directory=True)
        sha = 'a' * 40
        self.sup.upd('T1', state='integrating', build_worktree=str(self.work), candidate_sha=sha, approved_sha=sha)
        self.sup.cfg.raw['bundle'] = {'source': 'dist'}
        source = self.work / 'dist'
        source.mkdir()
        (source / 'index.html').write_text('bundle')
        pr = {'number': 1, 'state': 'MERGED', 'headRefOid': sha, 'baseRefName': 'main'}
        def export(*args):
            self.assertTrue(scratch.is_dir())
            self.sup.sweep_private_tasks()
            self.assertTrue(scratch.is_dir())
            destination = self.sup.state_dir / 'releases' / sha
            destination.mkdir(parents=True)
            runner.write_json(destination / 'build.json', {'task': 'T1', 'candidate_sha': sha})
        with patch.object(self.sup, 'gh', return_value=(0, json.dumps(pr), '')), \
                patch.object(self.sup, 'fetch'), patch.object(self.sup, 'is_ancestor', return_value=True), \
                patch.object(self.sup, 'guard_finish', side_effect=export):
            self.sup.verify_and_done(self.sup.task('T1'), pr)
        self.assertEqual(self.sup.task('T1')['state'], 'done')
        self.assertFalse(scratch.exists())
        self.assertEqual((self.private / 'save.json').read_text(), '{"season": 4}')
        events = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'private task scratch removed:%'")]
        self.assertEqual(len(events), 1)
        self.assertIn('(done)', events[0])

    def test_superseded_scratch_waits_for_live_jobs_and_checks(self):
        _, _, job = self.private_repo()
        self.sup.job_upd(job['id'], state='finished')
        self.sup.upd('T2', depends_on=[])
        scratch = Path(self.sup.private_task_environment(self.sup.task('T1'))['PRIVATE_TASK_DIR'])
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.sup.tx(immediate=True):
                self.sup.operator_task('supersede', 'T1', 'replacement', ['T2'])
                self.assertTrue(scratch.is_dir())
                raise RuntimeError('rollback')
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        job, _ = self.job(state='running')
        self.sup.operator_task('supersede', 'T1', 'replacement', ['T2'])
        self.assertTrue(scratch.exists())
        self.sup.job_upd(job['id'], state='finished')
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(self.sup.task('T1'), 'integration', 'candidate', str(self.work), [])
        self.sup.sweep_private_tasks()
        self.assertTrue(scratch.exists())
        self.sup.check_upd(cid, state='abandoned')
        self.sup.sweep_private_tasks()
        self.assertFalse(scratch.exists())
        self.assertTrue((self.private / 'save.json').exists())

    def test_private_cleanup_only_removes_old_abandoned_real_scratch_directories(self):
        self.private_repo()
        scratch = Path(self.sup.private_task_environment(self.sup.task('T1'))['PRIVATE_TASK_DIR'])
        abandoned = scratch.with_name('removed-task')
        recent = scratch.with_name('recent-task')
        for path in (abandoned, recent):
            path.mkdir()
            (path / 'pack').write_text('intermediate')
        old = runner.now() - 86401
        os.utime(abandoned, (old, old))
        os.utime(scratch, (old, old))
        (scratch.parent / 'symlink-task').symlink_to(self.private, target_is_directory=True)
        self.sup.sweep_private_tasks()
        self.assertFalse(abandoned.exists())
        self.assertTrue(recent.is_dir())
        self.assertTrue(scratch.is_dir())
        self.assertTrue((scratch.parent / 'symlink-task').is_symlink())
        self.assertEqual((self.private / 'save.json').read_text(), '{"season": 4}')
        scratch.parent.rename(self.private / 'canonical-scratch')
        (self.private / '.tasks').symlink_to(self.private / 'canonical-scratch', target_is_directory=True)
        self.sup.upd('T1', state='done')
        self.sup.sweep_private_tasks()
        self.assertTrue((self.private / 'canonical-scratch/T1').is_dir())

    def test_hold_during_merged_pr_lookup_or_verification_preserves_approval(self):
        sha = 'a' * 40
        for stage in ('lookup', 'verification'):
            with self.subTest(stage=stage):
                self.sup.upd('T1', state='approved', hold_reason=None, approved_at=runner.now(),
                             candidate_sha=sha, reviewed_sha=sha, approved_sha=sha,
                             last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
                operator = runner.Supervisor(self.config).open_db()
                operator.db.execute('PRAGMA busy_timeout=0')
                pr = {'number': 1, 'state': 'MERGED', 'headRefOid': sha, 'baseRefName': 'main'}
                def lookup(*args):
                    if stage == 'lookup':
                        operator.operator_task('hold', 'T1', 'inspect merged candidate')
                    return pr
                def view(*args):
                    operator.operator_task('hold', 'T1', 'inspect merged candidate')
                    return 0, json.dumps(pr), ''
                try:
                    with patch.object(self.sup, 'find_pr', side_effect=lookup), \
                            patch.object(self.sup, 'gh', side_effect=view), \
                            patch.object(self.sup, 'fetch'), patch.object(self.sup, 'is_ancestor', return_value=True), \
                            patch.object(self.sup, 'guard_finish') as cleanup:
                        self.sup.integrate_one()
                    task = self.sup.task('T1')
                    self.assertEqual(task['state'], 'integrating')
                    self.assertEqual(task['approved_sha'], sha)
                    self.assertEqual(task['hold_reason'], 'inspect merged candidate')
                    self.assertIsNone(task['question'])
                    cleanup.assert_not_called()
                finally:
                    operator.close()

    def test_playtest_gates_come_from_playtest_sections_of_feedback_on_main(self):
        text = ('# Feedback\n## Operator direction\nLEAF waits.\n## Playtest 2: week hub\nWaiting on WEEK and HUB-split.\n'
                '### Notes\nSee NESTED.\n```\n# not a heading playtest\nEXAMPLE\n```\nFENCED-after\n## Decision\nAFTER.\n'
                '## Weekly-loop playtest questions\n- QUESTION, DONE')
        ids = ['LEAF', 'WEEK', 'HUB', 'NESTED', 'FENCED', 'EXAMPLE', 'AFTER', 'QUESTION', 'MISSING', ['WEEK']]
        self.assertEqual(runner.playtest_gate_ids(text, ids), {'WEEK', 'HUB', 'NESTED', 'FENCED', 'QUESTION'})
        repo = self.root / 'repo'
        repo.mkdir()
        def git(*args):
            subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)
        git('init', '-q', '-b', 'main')
        (repo / 'docs').mkdir()
        (repo / 'docs/FEEDBACK.md').write_text('## Playtest 1\nWEEK\n')
        git('add', '.')
        git('-c', 'user.name=Unit', '-c', 'user.email=unit@example.invalid', 'commit', '-qm', 'feedback')
        git('remote', 'add', 'origin', str(repo))
        git('fetch', '-q', 'origin')
        (repo / 'docs/FEEDBACK.md').write_text('## Playtest 1\nLEAF\n')
        self.assertEqual(self.sup.playtest_feedback_text(), '## Playtest 1\nWEEK\n')

    def test_wrong_sha_or_contradictory_review_cannot_approve(self):
        cases = [
            {'reviewed_sha': 'b' * 40},
            {'findings': [{'severity': 'major', 'file': 'src/file.py', 'detail': 'Broken behavior', 'criterion': '1'}]},
            {'checks': [{'command': 'unit', 'result': 'fail', 'details': 'A real failure'}]},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                job, directory = self.job(kind='review')
                sha = 'a' * 40
                review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'Review', 'findings': [], 'checks': []}
                review.update(changes)
                runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
                with patch.object(self.sup, 'git', return_value=sha),\
                        patch.object(self.sup, 'tree_status', return_value=''),\
                        patch.object(self.sup, 'guard_finish'), patch.object(self.sup, 'gh') as github:
                    self.sup.finish_review(job, self.sup.task('T1'), {'kind': 'ok', 'result': review}, directory)
                    github.assert_not_called()
                self.assertNotEqual(self.sup.task('T1')['state'], 'approved')
                self.assertIsNone(self.sup.task('T1')['approved_sha'])

    def test_main_sync_preserves_review_retry_bound(self):
        self.repair_repo()
        self.sup.fetch()
        self.sup.upd('T1', state='review_pending', review_attempt=self.sup.cfg.max_attempts)
        self.sup.sync_task_trees()
        self.drain_main_sync()
        task = self.sup.task('T1')
        self.assertEqual(task['review_attempt'], self.sup.cfg.max_attempts)
        self.sup.launch_review(task, 'claude')
        self.assertIn('max review attempts', self.sup.task('T1')['question'])

    def test_continuous_sync_keeps_the_existing_integration_lease_rounds(self):
        base, candidate, main = self.repair_repo()
        self.sup.upd('T1', state='approved', findings=[])
        for value in (2, 3):
            (self.sup.cfg.repo / 'tools/autopilot.py').write_text('MAIN = %d\n' % value)
            if value == 3:
                self.repair_git(self.sup.cfg.repo, 'commit', '-am', 'next main')
            self.sup.fetch()
            self.sup.sync_task_trees()
            self.drain_main_sync()
            self.assertEqual(self.sup.task('T1')['state'], 'approved')
        self.assertIsNone(self.sup.active_lease())
        self.assertEqual(self.sup.integration_lease_status()['task'], 'T1')
        self.assertEqual(json.loads(self.sup.setting('integration_rounds:T1'))['count'], 2)

    def test_harness_bug_and_auth_outcomes_are_never_escalated(self):
        self.sup.upd('T1', attempt=self.sup.cfg.max_attempts)
        job, directory = self.job(kind='review', outcome={'kind': 'auth', 'error': 'not logged in'})
        with patch.object(self.sup, 'guard_finish'):
            self.sup.reconcile_jobs()
        self.assertEqual(self.sup.task('T1')['provider'], 'codex')
        self.sup.upd('T1', attempt=self.sup.cfg.max_attempts)
        for _ in range(2):
            self.sup.add_failure(self.sup.task('T1'), 'invalid_review', 'review tree HEAD moved', counted=False)
        task = self.sup.task('T1')
        self.assertTrue(task['question'].startswith('HARNESS BUG:'))
        self.assertEqual((task['provider'], task['escalation']), ('codex', None))
        self.assertEqual(self.escalation_events(), [])

    def test_review_trees_become_disposable_only_after_the_supervisor_finishes_them(self):
        calls = []
        def guard(*args):
            calls.append(args[0] if args[0] != 'register' else 'register' + ('+disposable' if '--disposable' in args else ''))
            return 0, '{}', ''
        for name in ('unit-t1-r2', 'unit-t1-i3', 'unit-t1-b1'):
            with self.subTest(name=name):
                calls.clear()
                tree = self.root / 'trees' / name
                tree.mkdir(parents=True, exist_ok=True)
                with patch.object(self.sup, 'guard_call', side_effect=guard):
                    self.sup.guard_finish(self.sup.task('T1'), str(tree), 'done')
                self.assertEqual(calls, ['finish'] if name.endswith('b1') else ['register+disposable', 'finish'])
        calls.clear()
        with patch.object(self.sup, 'guard_call', side_effect=guard), patch.object(self.sup, 'git', return_value=(1, '', '')):
            try:
                self.sup.new_tree(self.sup.task('T1'), 'r')
            except runner.SupervisorError:
                pass
        self.assertEqual(calls, ['create'])

    def test_recovered_main_refreshes_build_without_first_candidate_preserving_edits(self):
        git, base, job = self.candidate_repo()
        main_tree = self.root / 'main'
        subprocess.check_call(['git', '-C', str(self.work), 'worktree', 'add', '--quiet', '-b', 'later', str(main_tree), base])
        (main_tree / 'fixed').write_text('main repaired\n')
        subprocess.check_call(['git', '-C', str(main_tree), 'add', 'fixed'])
        subprocess.check_call(['git', '-C', str(main_tree), 'commit', '-qm', 'repair main'])
        main = subprocess.check_output(['git', '-C', str(main_tree), 'rev-parse', 'HEAD'], text=True).strip()
        self.sup.upd('T1', failures=[{'kind': 'base_broken', 'counted': False}])
        self.sup.job_upd(job['id'], state='done')
        with patch.object(self.sup, 'fetch', return_value=main), patch.object(self.sup, 'spawn', return_value=123):
            self.sup.upd('T1', state='queued')
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual(task['base_sha'], main)
        self.assertEqual(task['state'], 'building')
        self.assertEqual((self.work / 'src/value.py').read_text(), 'VALUE = 1\n')
        self.assertEqual((self.work / 'fixed').read_text(), 'main repaired\n')

    def test_scratch_is_kept_for_unfinished_tasks_and_unsafe_config_is_rejected(self):
        self.sup.cfg.scratch_dirs = ['.runtime']
        build, _ = self.scratch_tree('unit-t1-b1')
        for state in ('building', 'blocked', 'approved', 'integrating'):
            with self.subTest(state=state):
                self.sup.upd('T1', state=state, build_worktree=str(build), integration_phase='merged')
                self.sup.clear_scratch('T1', str(build))
                with patch.object(self.sup, 'guard_call', return_value=(0, 'retained', '')):
                    self.sup.guard_finish(self.sup.task('T1'), str(build), 'checks finished')
                self.assertTrue((build / '.runtime/check.log').exists())
        self.sup.upd('T1', state='done', integration_phase='merged')
        self.sup.upd('T2', state='done', integration_phase='merged')
        self.sup.clear_scratch('T1', str(self.root / 'trees'))
        self.sup.clear_scratch('T2', str(build))
        self.assertTrue((build / '.runtime/check.log').exists())
        raw = json.loads(self.config.read_text())
        for bad in (['../x'], ['/abs'], ['.git'], ['a/./b'], 'runtime', [3]):
            with self.subTest(bad=bad):
                self.config.write_text(json.dumps(dict(raw, scratch_dirs=bad)))
                with self.assertRaises(runner.SupervisorError):
                    runner.Config(self.config)

    def test_scratch_config_rejects_bundle_source_overlap_in_both_directions(self):
        raw = json.loads(self.config.read_text())
        for source in ('apps/web/dist', 'apps/web/dist/', 'apps/web/./dist', 'apps/web/cache/../dist'):
            for scratch in ('apps', 'apps/web/', 'apps/web/dist', 'apps//web/dist/', 'apps/web/dist/assets'):
                with self.subTest(source=source, scratch=scratch):
                    self.config.write_text(json.dumps(dict(raw, bundle={'source': source}, scratch_dirs=[scratch])))
                    with self.assertRaisesRegex(runner.SupervisorError, 'scratch_dirs entry .* overlaps bundle.source'):
                        runner.Config(self.config)
        allowed = ['.runtime', 'apps/web/dist-old', 'apps/web/node_modules', 'apps/website']
        self.config.write_text(json.dumps(dict(raw, bundle={'source': 'apps/web/dist'}, scratch_dirs=allowed)))
        self.assertEqual(runner.Config(self.config).scratch_dirs, allowed)
        for source in ('', '.'):
            with self.subTest(source=source):
                self.config.write_text(json.dumps(dict(raw, bundle={'source': source}, scratch_dirs=['.runtime'])))
                with self.assertRaisesRegex(runner.SupervisorError, 'overlaps bundle.source'):
                    runner.Config(self.config)

    def test_guard_finish_removes_ignored_output_only_from_clean_owned_trees(self):
        repo, (review, dirty, foreign, build, locked) = self.output_trees(
            'unit-t1-r1', 'unit-t1-r2', 'unit-t1-r3', 'unit-t1-b1', 'unit-t1-i4', owners={'unit-t1-r3': 'codex-session'})
        (dirty / 'notes.md').write_text('untracked work\n')
        subprocess.check_call(['git', '-C', str(repo), 'worktree', 'lock', str(locked)])
        self.sup.upd('T1', state='blocked', build_worktree=str(build))
        finished = {}
        def guard(*args):
            if args[0] == 'finish':
                finished[args[2]] = (Path(args[2]) / 'dist').exists()
                return 0, 'retained: local_changes' if args[2] == str(dirty) else 'removed', ''
            return 0, '', ''
        with patch.object(self.sup, 'guard_call', side_effect=guard):
            for tree in (review, dirty, foreign, build, locked, repo):
                self.sup.guard_finish(self.sup.task('T1'), str(tree), 'review finished')
        self.assertFalse(finished[str(review)])
        for rel in ('dist', 'node_modules', '.runtime'):
            self.assertFalse((review / rel).exists())
        self.assertEqual((review / 'src/app.js').read_text(), 'tracked\n')
        self.assertEqual((review / 'data/private/save.json').read_text(), 'output\n')
        for tree in (dirty, foreign, build, locked, repo):
            self.assertTrue(finished[str(tree)])
            self.assertEqual((tree / 'node_modules/pkg/index.js').read_text(), 'output\n')
        self.assertEqual((dirty / 'notes.md').read_text(), 'untracked work\n')
        retained = {r['path']: r['guard'] for r in self.sup.task('T1')['retained']}
        self.assertEqual(retained[str(dirty)], 'retained: local_changes')
        messages = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE task_id='T1'")]
        self.assertIn('build output cleared from %s: .runtime/, dist/, node_modules/' % review, messages)
        self.assertFalse([m for m in messages if m.startswith('build output') and str(review) not in m])

    def test_sweep_build_output_cleans_owned_retained_trees_and_reports(self):
        repo, (review, foreign, dirty) = self.output_trees('unit-t1-r1', 'unit-t1-r2', 'unit-t1-r3',
                                                           owners={'unit-t1-r2': 'codex-session'})
        (dirty / 'src/app.js').write_text('edited\n')
        self.sup.upd('T1', retained=[{'path': str(review), 'reason': 'review of abc finished'}])
        self.sup.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(runner.main(['--config', str(self.config), 'sweep-build-output', '--dry-run']), 0)
        self.assertIn('build output would be swept from %s: .runtime/, dist/, node_modules/' % review, out.getvalue())
        self.assertTrue((review / 'dist/index.html').exists())
        out, calls = io.StringIO(), []
        def guard(_, *args):
            calls.append(args[:3])
            return 0, 'retained: no_matching_merged_pr' if args[0] == 'finish' else '', ''
        with contextlib.redirect_stdout(out), patch.object(runner.Supervisor, 'guard_call', guard):
            self.assertEqual(runner.main(['--config', str(self.config), 'sweep-build-output']), 0)
        report = out.getvalue()
        self.assertEqual(calls, [('register', '--path', str(review)), ('finish', '--path', str(review))])
        self.assertIn('%s: guard retained: no_matching_merged_pr' % review, report)
        self.assertIn('build output swept from %s: .runtime/, dist/, node_modules/' % review, report)
        self.assertIn('%s: uncommitted work' % dirty, report)
        self.assertNotIn(str(foreign), report)
        self.assertIn('removed ignored build output in 1 of 2 supervisor-owned retained trees', report)
        self.assertFalse((review / 'dist').exists())
        self.assertEqual((review / 'data/private/save.json').read_text(), 'output\n')
        for tree in (foreign, dirty, repo):
            self.assertTrue((tree / 'node_modules/pkg/index.js').exists())
        self.assertEqual((dirty / 'src/app.js').read_text(), 'edited\n')
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        retained = self.sup.task('T1')['retained']
        self.assertEqual([(r['path'], r['reason']) for r in retained], [(str(review), 'review of abc finished')])

    def test_finish_preflight_clears_output_and_sweep_skips_unfinished_or_active_preflight_trees(self):
        repo, (done, fresh, active) = self.output_trees('unit-preflight-1', 'unit-preflight-2', 'unit-preflight-3')
        registry = json.loads(self.sup.cfg.guard_registry.read_text())
        del registry[str(fresh)]['finished_at']
        self.sup.cfg.guard_registry.write_text(json.dumps(registry))
        for tree in (done, active):
            (self.root / tree.name).mkdir()
            runner.write_json(self.root / tree.name / 'tree.json', {'path': str(tree)})
        self.sup.set_setting('environment_preflight', json.dumps({'check_dir': str(self.root / active.name)}))
        for rel in ('data/private/save.json', 'data/private'):
            (done / rel).unlink() if rel.endswith('.json') else (done / rel).rmdir()
        (done / 'data/private').symlink_to(self.sup.cfg.private_data['path'])
        finished = {}
        def guard(*args):
            if args[0] == 'finish':
                finished[args[2]] = (Path(args[2]) / 'node_modules').exists()
            return 0, 'retained', ''
        with patch.object(self.sup, 'guard_call', side_effect=guard):
            report = self.sup.finish_preflight(self.root / done.name)
            lines = self.sup.sweep_build_output()
        self.assertEqual(finished, {str(done): False})
        self.assertIn('build output cleared from %s' % done, report)
        self.assertNotIn(str(fresh), '\n'.join(lines))
        self.assertIn('%s: environment preflight in progress' % active, lines)
        for tree in (fresh, active):
            self.assertTrue((tree / 'node_modules/pkg/index.js').exists())
