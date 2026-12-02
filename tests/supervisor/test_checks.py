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


class ChecksTests(SupervisorCase):
    def test_check_scratch_is_created_exported_and_bound_to_job_identity(self):
        self.candidate_repo()
        supplied = dict(self.sup.check_environment(), TMPDIR='/stale/', TMP='/stale/', TEMP='/stale/', npm_config_cache='/stale/')
        previous = None
        spawn_check = self.sup.spawn_check
        for kind in ('validate', 'integration', 'main_sync', 'main_sync_checks', 'base_probe'):
            with self.subTest(kind=kind), patch.object(self.sup, 'spawn_check', return_value=123):
                cid = self.sup.start_check(self.sup.task('T1'), kind, kind, str(self.work), [], environment=supplied)
                row = self.sup.check_row(cid)
                cd = Path(row['check_dir'])
                environment = runner.read_json(cd / 'meta.json')['environment']
                expected = str(self.work / '.runtime/tmp' / ('check-%d' % cid)) + '/'
                for name in ('TMPDIR', 'TMP', 'TEMP'):
                    self.assertEqual(environment[name], expected)
                self.assertEqual(environment['npm_config_cache'], str(self.work / '.runtime/npm-cache') + '/')
                self.assertTrue(Path(expected).is_dir())
                self.assertTrue(Path(environment['npm_config_cache']).is_dir())
                self.assertEqual(row['environment_digest'], self.sup.check_environment_digest(self.sup.task('T1'), environment, None))
                if previous:
                    self.assertNotEqual(row['environment_digest'], previous)
                previous = row['environment_digest']
                with patch.object(runner.subprocess, 'Popen') as process, patch.object(runner, 'proc_start', return_value='unit'):
                    process.return_value.pid = 123
                    spawn_check(cid, cd)
                    self.assertEqual(process.call_args.kwargs['env'], environment)
                self.sup.check_upd(cid, state='abandoned')
        self.assertEqual(supplied['TMPDIR'], '/stale/')

    def test_per_job_scratch_prevents_reusing_a_different_check_environment(self):
        self.candidate_repo()
        source = self.reusable_check()
        with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
            cid = self.sup.start_check(self.sup.task('T1'), 'integration', 'candidate', str(self.work), [['unit-check']])
        spawn.assert_called_once()
        row = self.sup.check_row(cid)
        self.assertIsNone(row['reused_from'])
        self.assertNotEqual(row['environment_digest'], self.sup.check_row(source)['environment_digest'])

    @patch.object(runner, 'job_scratch_environment', return_value={})
    def test_private_scratch_environment_is_part_of_check_reuse_identity(self, scratch):
        self.private_repo()
        source = self.reusable_check()
        source_row = self.sup.check_row(source)
        with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
            for tid in ('T1', 'T2'):
                task = self.sup.task(tid)
                supplied = dict(self.sup.check_environment(), PRIVATE_TASK_DIR='/stale/scratch/')
                cid = self.sup.start_check(task, 'carry', 'candidate', str(self.work), [['unit-check']],
                                           environment=supplied)
                row = self.sup.check_row(cid)
                meta = runner.read_json(Path(row['check_dir']) / 'meta.json')
                expected = str(self.private / '.tasks' / tid) + '/'
                self.assertEqual(meta['environment']['PRIVATE_TASK_DIR'], expected)
                self.assertTrue(Path(expected).is_dir())
                self.assertEqual(row['environment_digest'], self.sup.check_environment_digest(
                    task, meta['environment'], None, [['unit-check']]))
                if tid == 'T1':
                    self.assertEqual(row['reused_from'], source)
                    self.assertEqual(row['environment_digest'], source_row['environment_digest'])
                    spawn.assert_not_called()
                else:
                    self.assertIsNone(row['reused_from'])
                    self.assertNotEqual(row['environment_digest'], source_row['environment_digest'])
                    spawn.assert_called_once()
                self.sup.check_upd(cid, state='abandoned')
                self.assertEqual(supplied['PRIVATE_TASK_DIR'], '/stale/scratch/')

    def reusable_check(self, commands=None, outcome=None, game=None):
        task = self.sup.task('T1')
        commands = commands if commands is not None else [['unit-check']]
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(task, 'validate', 'source', str(self.work), commands, game_check=game)
        self.sup.check_upd(cid, state='finished', started_at=runner.now() - 120, finished_at=runner.now(),
                           outcome=outcome or {'ok': True, 'evidence': [{'command': 'unit-check', 'rc': 0}]})
        self.sup.close_check(self.sup.check_row(cid), 'consumed')
        return cid

    @patch.object(runner, 'job_scratch_environment', return_value={})
    def test_identical_dirty_tree_reuses_across_phases_and_records_source(self, scratch):
        git, base, job = self.candidate_repo()
        before = git('diff', '--cached')
        source = self.reusable_check()
        tree = self.sup.check_row(source)['tree_id']
        self.assertEqual(git('diff', '--cached'), before)
        git('add', '-A')
        git('commit', '-qm', 'candidate')
        self.assertEqual(tree, git('rev-parse', 'HEAD^{tree}'))
        with patch.object(self.sup, 'spawn_check') as spawn:
            for kind in ('validate', 'carry', 'integration', 'main_sync_checks'):
                cid = self.sup.start_check(self.sup.task('T2'), kind, git('rev-parse', 'HEAD'),
                                           str(self.work), [['unit-check']])
                row = self.sup.check_row(cid)
                self.assertEqual(row['reused_from'], source)
                self.assertEqual(row['state'], 'finished')
                self.assertIn('check reused', self.last_event())
                self.assertIn('source check %d' % source, self.last_event())
                self.assertTrue(self.sup.close_check(row, 'consumed')[0])
            spawn.assert_not_called()
        stats = self.sup.check_reuse_stats()
        self.assertEqual(stats['runs'], 1)
        self.assertEqual(stats['reuses'], 4)
        self.assertAlmostEqual(stats['estimated_minutes_saved'], 8, places=1)
        self.sup.cfg.repo = self.work
        self.assertEqual(self.sup.status_data()['check_reuse_24h'], stats)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.sup.print_status()
        self.assertIn('1 runs, 4 reuses, 8.0 estimated minutes saved', output.getvalue())
        digest, _ = self.sup.build_digest()
        self.assertIn('1 runs, 4 reuses, 8.0 estimated minutes saved', digest.read_text())
        self.sup.check_upd(source, finished_at=runner.now() - 86401)
        with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
            cid = self.sup.start_check(self.sup.task('T2'), 'validate', 'expired', str(self.work), [['unit-check']])
            spawn.assert_called_once()
        self.sup.check_upd(cid, state='abandoned')


    @patch.object(runner, 'job_scratch_environment', return_value={})
    def test_check_reuse_key_and_expiry_misses_run_commands(self, scratch):
        git, base, job = self.candidate_repo()
        source = self.reusable_check()
        original = (self.work / 'src/value.py').read_text()
        def launch(commands=None, environment=None):
            with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
                cid = self.sup.start_check(self.sup.task('T1'), 'carry', 'new', str(self.work),
                                           commands or [['unit-check']], environment=environment)
                spawn.assert_called_once()
            self.assertIsNone(self.sup.check_row(cid)['reused_from'])
            self.sup.check_upd(cid, state='abandoned')
        (self.work / 'src/value.py').write_text('VALUE = 2')
        launch()
        (self.work / 'src/value.py').write_text(original)
        launch([['unit-check', 'extra']])
        launch(environment=dict(self.sup.check_environment(), CI='changed'))
        self.sup.check_upd(source, finished_at=runner.now() - 86401)
        launch()

    @patch.object(runner, 'job_scratch_environment', return_value={})
    def test_reused_integration_check_pauses_lease_until_accepted_and_keeps_status(self, scratch):
        with patch.object(runner, 'now', return_value=1000) as clock:
            git, base, job = self.candidate_repo()
            source = self.reusable_check()
            git('add', '-A')
            git('commit', '-qm', 'candidate')
            sha = git('rev-parse', 'HEAD')
            self.sup.cfg.repo = self.work
            self.sup.upd('T1', state='approved', approved_at=1000, candidate_sha=sha, reviewed_sha=sha,
                         approved_sha=sha, integration_phase='checked',
                         last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
            self.sup.grant_integration_lease(self.sup.task('T1'), 2)
            clock.return_value = 1010
            with patch.object(self.sup, 'spawn_check') as spawn:
                cid = self.sup.start_check(self.sup.task('T1'), 'integration', sha, str(self.work), [['unit-check']])
                spawn.assert_not_called()
            row = self.sup.check_row(cid)
            self.assertEqual(row['reused_from'], source)
            self.assertEqual(self.sup.lease_record()['pause_reason'], 'integration checks pending acceptance')
            clock.return_value = 1200
            status = self.sup.status_data()
            lease = status['integration_lease']
            self.assertEqual((lease['task'], lease['active_seconds'], lease['paused_seconds']), ('T1', 10, 190))
            self.assertEqual(status['check_reuse_24h']['reuses'], 1)
            self.assertFalse(self.sup.lease_blocks(self.sup.task('T2')))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.sup.print_status()
            self.assertIn('integration lease: T1;', output.getvalue())
            self.assertIn('integration checks pending acceptance', output.getvalue())
            self.assertIn('1 reuses', output.getvalue())
            self.assertTrue(self.sup.close_check(row, 'consumed')[0])
            self.sup.upd('T1', integration_phase='checked')
            clock.return_value = 1210
            self.assertEqual(self.sup.active_lease()['active_seconds'], 20)
            self.assertTrue(self.sup.lease_blocks(self.sup.task('T2')))

    @patch.object(runner, 'job_scratch_environment', return_value={})
    def test_failed_timed_out_base_broken_and_mutated_checks_are_not_reused(self, scratch):
        git, base, job = self.candidate_repo()
        for outcome in ({'ok': False, 'evidence': [{'rc': 1}]},
                        {'ok': False, 'evidence': [{'rc': 124, 'timed_out': True}]},
                        {'ok': False, 'evidence': [{'rc': 1, 'attribution': 'base_broken'}]},
                        {'ok': True, 'evidence': [{'rc': 0, 'attribution': 'flaky'}]}):
            with self.subTest(outcome=outcome):
                source = self.reusable_check(outcome=outcome)
                self.assertFalse(self.sup.check_row(source)['reusable'])
                with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
                    cid = self.sup.start_check(self.sup.task('T1'), 'validate', 'next', str(self.work), [['unit-check']])
                    spawn.assert_called_once()
                self.sup.check_upd(cid, state='abandoned')
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(self.sup.task('T1'), 'validate', 'mutated', str(self.work), [['unit-check']])
        (self.work / 'src/value.py').write_text('VALUE = 3')
        self.sup.check_upd(cid, state='finished', outcome={'ok': True, 'evidence': [{'rc': 0}]})
        self.sup.close_check(self.sup.check_row(cid), 'consumed')
        self.assertFalse(self.sup.check_row(cid)['reusable'])

    @patch.object(runner, 'job_scratch_environment', return_value={})
    def test_fast_check_base_and_tool_identity_are_part_of_environment(self, scratch):
        git, base, job = self.candidate_repo()
        command = self.root / 'unit-check'
        command.write_text('first version')
        command.chmod(0o700)
        game = {'command': [str(command)], 'mode': 'fast', 'base_ref': base}
        source = self.reusable_check(commands=[[str(command)]], game=game)
        with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
            for changed in (dict(game, base_ref='f' * 40), game):
                if changed == game:
                    command.write_text('second version')
                cid = self.sup.start_check(self.sup.task('T1'), 'validate', 'new', str(self.work),
                                           [[str(command)]], game_check=changed)
                self.assertIsNone(self.sup.check_row(cid)['reused_from'])
                self.sup.check_upd(cid, state='abandoned')
            self.assertEqual(spawn.call_count, 2)

    def test_legacy_check_rows_migrate_without_becoming_reusable(self):
        self.sup.db.execute('DROP TABLE checks')
        self.sup.db.execute('CREATE TABLE checks(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, key TEXT, '
                            'job_id INTEGER, state TEXT, check_dir TEXT, worktree TEXT, disposable INTEGER DEFAULT 0, '
                            'pid INTEGER, proc_start TEXT, created_at REAL, started_at REAL, finished_at REAL, '
                            'outcome TEXT, reruns INTEGER DEFAULT 0, dispatch_ticks INTEGER DEFAULT 0)')
        self.sup.db.execute("CREATE UNIQUE INDEX checks_one_per_task ON checks(task_id) WHERE state IN ('running','finished')")
        self.sup.db.execute("INSERT INTO checks(id,task_id,state,outcome) VALUES (7,'T1','consumed',?)",
                            (json.dumps({'ok': True}),))
        self.sup.db.commit()
        self.sup.close()
        self.sup.open_db()
        row = self.sup.check_row(7)
        self.assertIsNone(row['tree_id'])
        self.assertFalse(row['reusable'])
        self.assertIsNotNone(self.sup.db.execute("SELECT 1 FROM sqlite_master WHERE name='checks_one_per_task'").fetchone())
        self.assertEqual(json.loads(row['outcome']), {'ok': True})
        self.assertTrue(self.sup.close_check(row, 'consumed')[0])

    def test_checks_defer_before_setup_and_integration_bypasses(self):
        setup = Mock(return_value=(str(self.work), None))
        self.sup.spawn_check = Mock(return_value=123)
        with patch.object(runner.capacity.os, 'getloadavg', return_value=(65, 0, 0)), patch.object(runner.capacity.os, 'cpu_count', return_value=14):
            self.sup.run_checks(self.sup.task('T1'), 'validate', 'build-1', setup=setup)
            setup.assert_not_called()
            self.sup.spawn_check.assert_not_called()
            with self.sup.capacity.gate_in_progress(os.getpid()):
                cid = self.sup.start_check(self.sup.task('T1'), 'integration', 'sha', str(self.work), [])
            self.assertIsNotNone(cid)
            self.sup.spawn_check.assert_called_once()
            self.sup.check_upd(cid, state='consumed')
        self.sup.run_checks(self.sup.task('T1'), 'validate', 'build-1', setup=setup)
        setup.assert_called_once()
        self.assertEqual(self.sup.spawn_check.call_count, 2)

    def test_environment_change_retires_old_mounts_and_finished_check_results(self):
        git, raw = self.preflight_project()
        repo = self.root / 'repo'
        (repo / 'accept-mount').touch()
        git('add', 'accept-mount')
        git('commit', '-qm', 'accept mount')
        self.mount_config(raw)
        self.sup.cfg = runner.Config(self.config)
        self.sup.set_setting('environment_accepted', json.dumps(self.sup.cfg.environment()))
        self.sup.reload_environment()
        self.sup.upd('T1', build_worktree=str(repo))
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(self.sup.task('T1'), 'integration', 'old-environment', str(repo), [])
        self.sup.check_upd(cid, state='finished', outcome={'ok': True, 'evidence': []})
        old_target = (repo / 'data/private').resolve()
        replacement = self.root.resolve() / 'replacement-data'
        replacement.mkdir()
        raw['private_data']['path'] = str(replacement)
        self.config.write_text(json.dumps(raw))
        self.wait_for_preflight()
        self.assertEqual(self.sup.check_row(cid)['state'], 'abandoned')
        self.assertFalse(os.path.lexists(repo / 'data/private'))
        self.assertTrue(old_target.is_dir())
        self.sup.prepare_private_data(str(repo))
        self.assertEqual((repo / 'data/private').resolve(), replacement)

    def test_crash_after_commit_recovers_without_new_commit_or_double_attempt(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        git('commit', '--allow-empty', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        (self.work / 'src').mkdir()
        (self.work / 'src/value.py').write_text('VALUE = 1\n')
        job, directory = self.job()
        self.sup.upd('T1', base_sha=base)
        original_update = self.sup.upd
        def interrupted_update(tid, **values):
            original_update(tid, **values)
            if values.get('state') == 'review_pending':
                raise SystemExit('simulated coordinator interruption')
        with patch.object(self.sup, 'run_checks', return_value=(True, [])),\
                patch.object(self.sup, 'upd', side_effect=interrupted_update), self.assertRaises(SystemExit):
            self.sup.reconcile_jobs()
        candidate = git('rev-parse', 'HEAD')
        self.assertNotEqual(candidate, base)
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        with patch.object(self.sup, 'run_checks', side_effect=AssertionError('a validated own commit should be adopted')):
            self.sup.reconcile_jobs()
        self.assertEqual(git('rev-parse', 'HEAD'), candidate)
        self.assertEqual(self.sup.task('T1')['state'], 'review_pending')
        self.assertEqual(self.sup.task('T1')['attempt'], 1)
        self.assertEqual(self.sup.task('T1')['candidate_sha'], candidate)

    def test_revision_that_deletes_a_file_added_by_an_earlier_attempt_commits(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        git('commit', '--allow-empty', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        (self.work / 'src').mkdir()
        (self.work / 'src/old.json').write_text('{}\n')
        (self.work / 'src/new.json').write_text('{}\n')
        git('add', '-A')
        git('commit', '-m', 'attempt 1')
        first = git('rev-parse', 'HEAD')
        (self.work / 'src/old.json').unlink()
        self.sup.upd('T1', build_worktree=str(self.work), base_sha=base, candidate_sha=first)
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            ok, kind, detail, info = self.sup.validate_and_commit(self.sup.task('T1'), self.sup.state_dir / 'jobs', 1)
        self.assertEqual((ok, kind), (True, None), detail)
        self.assertNotEqual(info['sha'], first)
        self.assertEqual(git('status', '--porcelain'), '')
        self.assertEqual(info['paths'], ['src/new.json'])

    def test_commit_skips_base_paths_already_deleted_by_an_earlier_attempt(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (self.work / 'src').mkdir()
        (self.work / 'src/shared.json').write_text('{}\n')
        git('add', '-A')
        git('commit', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        (self.work / 'src/shared.json').unlink()
        (self.work / 'src/new.json').write_text('{}\n')
        git('add', '-A')
        git('commit', '-m', 'attempt 1')
        first = git('rev-parse', 'HEAD')
        (self.work / 'src/new.json').write_text('{"v": 2}\n')
        self.sup.upd('T1', build_worktree=str(self.work), base_sha=base, candidate_sha=first)
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            ok, kind, detail, info = self.sup.validate_and_commit(self.sup.task('T1'), self.sup.state_dir / 'jobs', 1)
        self.assertEqual((ok, kind), (True, None), detail)
        self.assertEqual(git('status', '--porcelain'), '')
        self.assertEqual(git('show', 'HEAD:src/new.json'), '{"v": 2}')

    def test_approval_survives_main_advance_only_when_task_diff_and_owned_paths_are_untouched(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        for main_path, expected in [('other/notes.txt', 'approved'), ('src/shared.py', 'review_pending')]:
            with self.subTest(main_path=main_path):
                subprocess.run(['rm', '-rf', str(self.work)], check=True)
                self.work.mkdir()
                git('init', '-q', '-b', 'main')
                git('config', 'user.name', 'Unit Test')
                git('config', 'user.email', 'unit@example.invalid')
                git('commit', '-q', '--allow-empty', '-m', 'base')
                base = git('rev-parse', 'HEAD')
                git('checkout', '-q', '-b', 'task')
                (self.work / 'src').mkdir()
                (self.work / 'src/value.py').write_text('VALUE = 1\n')
                git('add', '-A')
                git('commit', '-q', '-m', 'candidate')
                candidate = git('rev-parse', 'HEAD')
                git('checkout', '-q', 'main')
                (self.work / main_path).parent.mkdir(parents=True, exist_ok=True)
                (self.work / main_path).write_text('main moved\n')
                git('add', '-A')
                git('commit', '-q', '-m', 'main moved')
                main = git('rev-parse', 'HEAD')
                git('update-ref', 'refs/remotes/origin/main', main)
                git('checkout', '-q', 'task')
                self.sup.upd('T1', state='approved', build_worktree=str(self.work), base_sha=base, candidate_sha=candidate,
                             reviewed_sha=candidate, approved_sha=candidate, integration_attempt=0,
                             last_review_result={'verdict': 'approve', 'reviewed_sha': candidate, 'summary': 'ok',
                                                 'findings': [], 'checks': []})
                with patch.object(self.sup, 'run_checks', return_value=(True, [])):
                    self.sup.reconcile_stale(self.sup.task('T1'), main)
                task = self.sup.task('T1')
                self.assertEqual(task['state'], expected)
                self.assertEqual(task['base_sha'], main)
                if expected == 'approved':
                    self.assertEqual(task['approved_sha'], task['candidate_sha'])
                    self.assertEqual(task['last_review_result']['carried_to'][-1]['from'], candidate)
                    self.assertEqual(task['integration_attempt'], 0)
                else:
                    self.assertIsNone(task['approved_sha'])
                self.assertIsNone(task['conflict'])

    def test_repair_refresh_merges_main_and_keeps_ownership_and_review_gate(self):
        base, candidate, main = self.repair_repo()
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        head = self.repair_git(self.work, 'rev-parse', 'HEAD')
        self.assertEqual(self.repair_git(self.work, 'show', '-s', '--format=%P', head), candidate + ' ' + main)
        self.assertEqual((task['base_sha'], task['candidate_sha']), (main, head))
        self.assertIsNone(task['reviewed_sha'])
        self.assertIsNone(task['approved_sha'])
        self.assertEqual(self.repair_git(self.work, 'status', '--porcelain'), '')
        job = self.sup.live_jobs()[0]
        self.assertEqual((job['base_sha'], job['candidate_sha']), (main, head))
        self.assertIn('Base commit: ' + main, (Path(job['job_dir']) / 'prompt.txt').read_text())
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            ok, kind, detail, info = self.sup.validate_and_commit(task, Path(job['job_dir']), job['id'])
        self.assertTrue(ok, (kind, detail))
        self.assertEqual(info['paths'], ['src/value.py'])
        (self.work / 'tools/autopilot.py').write_text('WORKER = 1\n')
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            result = self.sup.validate_and_commit(task, self.sup.state_dir / 'jobs', 99)
        self.assertEqual(result[1], 'ownership')

    def test_main_sync_does_not_touch_live_workers_or_checks(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        job, _ = self.job(kind='review', state='running', sha=candidate)
        self.sup.upd('T1', state='blocked')
        self.sup.sync_task_trees()
        self.assertIsNone(self.sup.active_check('T1'))
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
        self.sup.job_upd(job['id'], state='finished')
        with patch.object(self.sup, 'spawn_check', return_value=123):
            self.sup.start_check(self.sup.task('T1'), 'integration', candidate, str(self.work), [])
        self.sup.sync_task_trees()
        self.assertEqual(self.sup.active_check('T1')['kind'], 'integration')
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
        self.sup.check_upd(self.sup.active_check('T1')['id'], state='abandoned')
        self.sup.upd('T1', state='integrating', integration_phase='merge_requested')
        self.sup.sync_task_trees()
        self.assertIsNone(self.sup.active_check('T1'))

    def test_main_sync_lost_attribution_preserves_phase_and_deferred_admission(self):
        base, candidate, main = self.repair_repo()
        self.sup.set_setting('build_refresh:T1', json.dumps({
            'continuous': True, 'worktree': str(self.work), 'main': main, 'commit': candidate}))
        context = {'worktree': str(self.work), 'phase': 'base'}
        environment = dict(self.sup.check_environment(), SYNC_FIXTURE='original')
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(self.sup.task('T1'), 'main_sync_checks', candidate, str(self.sup.cfg.repo),
                                       [[sys.executable, '-c', 'pass']], disposable=True,
                                       attribution=context, environment=environment)
            self.sup.rerun_check(self.sup.check_row(cid))
            row = self.sup.active_check('T1')
            self.assertNotEqual(row['id'], cid)
            meta = runner.read_json(Path(row['check_dir']) / 'meta.json')
            self.assertEqual(meta['attribution'], context)
            self.assertEqual(meta['environment'], dict(environment, **runner.job_scratch_environment(meta['cwd'], 'check-%d' % meta['check_id'])))
            self.assertTrue(row['disposable'])
            with patch.object(self.sup, 'machine_admission', side_effect=[{'deferred': False}, {'deferred': True}]):
                self.sup.rerun_check(row)
            self.assertEqual(self.sup.active_check('T1')['id'], row['id'])
            self.assertEqual(self.sup.active_check('T1')['state'], 'running')

    def test_sync_intent_excludes_dispatch_and_integration_between_jobs(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.sup.upd('T1', state='approved', integration_phase='checked')
        with patch.object(self.sup, 'spawn_check', return_value=123):
            self.sup.sync_task_trees()
        row = self.sup.active_check('T1')
        self.sup.check_upd(row['id'], state='lost')
        with patch.object(self.sup, 'integrate') as integrate:
            self.sup.integrate_one()
        integrate.assert_not_called()
        for state, provider, kind in [('queued', 'codex', 'building'), ('review_pending', 'claude', 'reviewing')]:
            self.sup.upd('T1', state=state)
            task = self.sup.task('T1')
            self.assertFalse(self.sup.dispatch_queue(provider, runner.now()))
            self.assertFalse(self.sup.claim_task(task, kind))

    def test_failed_check_repair_refresh_keeps_unstaged_and_untracked_edits(self):
        base, candidate, main = self.repair_repo()
        self.repair_git(self.work, 'config', 'merge.autostash', 'true')
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        (self.work / 'src/new.py').write_text('NEW = 1\n')
        directory = self.sup.state_dir / 'jobs'
        directory.mkdir(exist_ok=True)
        self.sup.upd('T1', state='building', findings=[])
        with patch.object(self.sup, 'run_checks', return_value=(False, [{'rc': 1, 'details': 'value check failed'}])):
            ok, kind, detail, info = self.sup.validate_and_commit(self.sup.task('T1'), directory, 99)
        self.assertEqual((ok, kind), (False, 'checks_failed'))
        self.sup.fail_build(self.sup.task('T1'), kind, detail)
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha']), ('building', main))
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD^1'), candidate)
        self.assertEqual((self.work / 'src/value.py').read_text(), 'VALUE = 3\n')
        self.assertEqual(self.repair_git(self.work, 'show', ':src/value.py'), 'VALUE = 2')
        self.assertEqual((self.work / 'src/new.py').read_text(), 'NEW = 1\n')
        self.assertEqual(self.repair_git(self.work, 'show', 'HEAD:src/value.py'), 'VALUE = 2')
        job = self.sup.live_jobs()[0]
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            ok, kind, detail, info = self.sup.validate_and_commit(task, Path(job['job_dir']), job['id'])
        self.assertTrue(ok, (kind, detail))
        self.assertEqual(info['paths'], ['src/new.py', 'src/value.py'])

    def test_fast_game_checks_validate_and_carry_but_integration_runs_full(self):
        self.private_repo()
        raw = json.loads(self.config.read_text())
        raw['game_check_fast'] = ['npm', 'run', 'check:affected']
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        self.sup.cfg.checks = [['python3', '-m', 'unittest']]
        base = 'b' * 40
        self.sup.upd('T1', base_sha=base)
        (self.work / 'package.json').write_text(json.dumps({'scripts': {'check': 'full', 'check:affected': 'fast'}}))
        (self.work / 'package-lock.json').write_text('{}')
        for kind in ('validate', 'carry', 'integration'):
            with self.subTest(kind=kind), patch.object(self.sup, 'spawn_check', return_value=123), \
                    patch.object(self.sup, 'integration_tree', return_value=(str(self.work), None)):
                task = self.sup.task('T1')
                if kind == 'integration':
                    self.assertIsNone(self.sup.integration_checks(task, 'a' * 40))
                else:
                    self.assertIsNone(self.sup.run_checks(task, kind, kind, str(self.work)))
                row = self.sup.active_check('T1')
                meta = runner.read_json(Path(row['check_dir']) / 'meta.json')
                fast = kind != 'integration'
                expected = self.sup.cfg.game_check_fast if fast else self.sup.cfg.game_check
                self.assertEqual(meta['commands'], [['npm', 'ci'], ['python3', '-m', 'unittest'], expected])
                self.assertEqual(meta['game_check']['mode'], 'fast' if fast else 'full')
                self.assertEqual(meta['game_check']['base_ref'], base)
                self.assertEqual(meta['game_check']['index'], 2)
                self.assertTrue((self.work / 'local/private').is_symlink())
                runner.remove_private_mount(str(self.work), self.sup.cfg.private_data)
                self.sup.db.execute('DELETE FROM checks')
                self.sup.db.commit()

    def test_missing_fast_script_falls_back_to_full_and_records_an_event(self):
        self.sup.cfg.game_check_fast = ['npm', 'run', 'check:affected']
        self.sup.upd('T1', base_sha='b' * 40)
        (self.work / 'package.json').write_text(json.dumps({'scripts': {'check': 'full'}}))
        for kind in ('validate', 'carry'):
            with self.subTest(kind=kind), patch.object(self.sup, 'spawn_check', return_value=123):
                self.assertIsNone(self.sup.run_checks(self.sup.task('T1'), kind, kind, str(self.work)))
                row = self.sup.active_check('T1')
                meta = runner.read_json(Path(row['check_dir']) / 'meta.json')
                self.assertEqual(meta['commands'], [self.sup.cfg.game_check])
                self.assertEqual(meta['game_check']['mode'], 'full')
                event = self.sup.db.execute('SELECT task_id,message FROM events WHERE message LIKE ? ORDER BY id DESC',
                                            ('%falling back to full game check%',)).fetchone()
                self.assertEqual(event['task_id'], 'T1')
                self.assertIn(kind + ' fast game check unavailable', event['message'])
                self.assertIn('check:affected', event['message'])
                self.assertEqual(self.sup.task('T1')['failures'], [])
                self.sup.db.execute('DELETE FROM checks')
                self.sup.db.commit()

    def test_optional_fast_check_preserves_full_checks_and_required_script_gate(self):
        self.assertIsNone(self.sup.cfg.game_check_fast)
        pkg = self.work / 'package.json'
        pkg.write_text(json.dumps({'scripts': {'check': 'full', 'check:affected': 'fast'}}))
        plan = self.sup.game_check_plan(self.sup.task('T1'), 'validate', str(self.work))
        self.assertEqual((plan['mode'], plan['command']), ('full', self.sup.cfg.game_check))
        self.sup.cfg.game_check_fast = ['npm', 'run', 'check:affected']
        pkg.write_text(json.dumps({'scripts': {'check:affected': 'fast'}}))
        with patch.object(self.sup, 'git', return_value=(0, '', '')):
            self.assertIn('required "check" script', self.sup.required_check_violation(str(self.work), 'b' * 40))
        self.sup.cfg.game_check = None
        self.assertIsNone(self.sup.game_check_plan(self.sup.task('T1'), 'validate', str(self.work)))
        self.assertEqual(self.sup.check_commands(str(self.work)), [])

    def test_lost_fast_check_reruns_with_its_original_command_and_base(self):
        self.sup.cfg.game_check_fast = ['npm', 'run', 'check:affected']
        (self.work / 'package.json').write_text(json.dumps({'scripts': {'check': 'full', 'check:affected': 'fast'}}))
        self.sup.upd('T1', state='integrating', base_sha='b' * 40)
        with patch.object(self.sup, 'spawn_check', return_value=123):
            self.sup.run_checks(self.sup.task('T1'), 'carry', 'c:d', str(self.work))
            row = self.sup.active_check('T1')
            before = runner.read_json(Path(row['check_dir']) / 'meta.json')
            self.sup.cfg.game_check_fast = ['npm', 'run', 'changed']
            self.sup.upd('T1', base_sha='c' * 40)
            with patch.object(self.sup, 'check_owned', return_value=True):
                self.sup.rerun_check(row)
        after = runner.read_json(Path(self.sup.active_check('T1')['check_dir']) / 'meta.json')
        self.assertEqual(after['commands'], before['commands'])
        self.assertEqual(after['game_check'], before['game_check'])

    def test_lost_attribution_check_keeps_context_while_admission_defers(self):
        self.sup.upd('T1', state='integrating')
        context = {'phase': 'candidate', 'base': 'b' * 40, 'checks': ['original-check']}
        environment = dict(self.sup.check_environment(), ATTRIBUTION_FIXTURE='original')
        game = {'mode': 'fast', 'base_ref': 'b' * 40}
        commands = [['npm', 'run', 'check:affected']]
        with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
            cid = self.sup.start_check(self.sup.task('T1'), 'carry', 'b:c', str(self.work), commands,
                                       attribution=context, environment=environment, game_check=game)
            row = self.sup.check_row(cid)
            before = runner.read_json(Path(row['check_dir']) / 'meta.json')
            with patch.object(self.sup, 'machine_admission', return_value={'deferred': True}):
                self.sup.rerun_check(row)
            self.assertEqual(self.sup.active_check('T1')['id'], cid)
            with patch.object(self.sup, 'machine_admission', side_effect=[{'deferred': False}, {'deferred': True}]):
                self.sup.rerun_check(row)
            retained = self.sup.active_check('T1')
            self.assertEqual((retained['id'], retained['state'], retained['reruns']), (cid, 'running', 0))
            self.assertIsNone(retained['finished_at'])
            spawn.assert_called_once()
            self.sup.rerun_check(retained)
        restarted = self.sup.active_check('T1')
        after = runner.read_json(Path(restarted['check_dir']) / 'meta.json')
        self.assertEqual(restarted['reruns'], 1)
        self.assertEqual(self.sup.check_row(cid)['state'], 'lost')
        for key in ('commands', 'game_check', 'attribution'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['environment'], dict(before['environment'], **runner.job_scratch_environment(after['cwd'], 'check-%d' % after['check_id'])))

    def test_attribution_deferral_preserves_pending_phase_and_base_tree(self):
        git, base, job = self.candidate_repo()
        command = [sys.executable, '-c', 'pass']
        base_tree = self.root / 'base-probe'
        base_tree.mkdir()
        environment = dict(self.sup.check_environment(), ATTRIBUTION_FIXTURE='original')
        with patch.object(self.sup, 'spawn_check', return_value=123), \
                patch.object(self.sup, 'guard_finish') as finish:
            cid = self.sup.start_check(self.sup.task('T1'), 'validate', str(job['id']), str(self.work),
                                       [command], job['id'], environment=environment)
            self.sup.check_upd(cid, state='finished', outcome={'ok': False, 'evidence': [{'rc': 1, 'tail': 'failed'}]})
            with patch.object(self.sup, 'machine_admission', return_value={'deferred': True}), \
                    patch.object(self.sup, 'attribution_tree') as create:
                self.assertTrue(self.sup.attribute_check(self.sup.check_row(cid)))
                create.assert_not_called()
            with patch.object(self.sup, 'attribution_tree', return_value=str(base_tree)), \
                    patch.object(self.sup, 'machine_admission', side_effect=[{'deferred': False}, {'deferred': True}]):
                self.assertTrue(self.sup.attribute_check(self.sup.check_row(cid)))
            self.assertEqual(self.sup.active_check('T1')['id'], cid)
            self.assertEqual(self.sup.check_row(cid)['state'], 'finished')
            finish.assert_called_once_with(self.sup.task('T1'), str(base_tree), 'attribution deferred')
            finish.reset_mock()
            with patch.object(self.sup, 'attribution_tree', return_value=str(base_tree)):
                self.sup.attribute_check(self.sup.check_row(cid))
            probe = self.sup.active_check('T1')
            self.sup.check_upd(probe['id'], state='finished', outcome={'ok': True, 'evidence': [{'rc': 0}]})
            with patch.object(self.sup, 'machine_admission', side_effect=[{'deferred': False}, {'deferred': True}]):
                self.assertTrue(self.sup.attribute_check(self.sup.check_row(probe['id'])))
            self.assertEqual(self.sup.active_check('T1')['id'], probe['id'])
            finish.assert_not_called()
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        with patch.object(self.sup, 'spawn_check', return_value=123), patch.object(self.sup, 'guard_finish') as finish:
            self.assertTrue(self.sup.attribute_check(self.sup.active_check('T1')))
            finish.assert_called_once_with(self.sup.task('T1'), str(base_tree), 'base attribution passed')
        retry = self.sup.active_check('T1')
        meta = runner.read_json(Path(retry['check_dir']) / 'meta.json')
        self.assertEqual(meta['attribution']['phase'], 'candidate')
        self.assertEqual(meta['attribution']['checks'], [str(Path(self.sup.check_row(cid)['check_dir'])), probe['check_dir']])
        self.assertEqual(meta['environment'], dict(environment, **runner.job_scratch_environment(meta['cwd'], 'check-%d' % meta['check_id'])))
        self.assertEqual(meta['commands'], [command])
        self.assertEqual(retry['worktree'], str(self.work))
        self.assertEqual(self.sup.task('T1')['failures'], [])

    def test_check_attribution_base_flaky_and_candidate_attempts(self):
        for mode, expected, attempts in [('base', 'base_broken', 0), ('flaky', 'flaky', 0),
                                         ('candidate', 'checks_failed', 1)]:
            with self.subTest(mode=mode):
                fixture = SupervisorCase('runTest')
                fixture.setUp()
                try:
                    git, base, job, command, tree = fixture.attribution_fixture(mode)
                    with patch.object(fixture.sup, 'new_tree', side_effect=tree), \
                            patch.object(fixture.sup, 'guard_finish'):
                        fixture.drive_attribution(job)
                    task = fixture.sup.task('T1')
                    self.assertEqual(task['attempt'], attempts)
                    self.assertEqual(task['review_attempt'] or 0, 0)
                    self.assertEqual(task['failures'][-1]['kind'], expected)
                    self.assertEqual(task['failures'][-1]['counted'], bool(attempts))
                    self.assertEqual(task['state'], 'review_pending' if mode == 'flaky' else 'queued')
                    checks = [dict(r) for r in fixture.sup.db.execute('SELECT * FROM checks ORDER BY id')]
                    self.assertEqual(len(checks), 2 if mode == 'base' else 3)
                    environment = runner.read_json(Path(checks[0]['check_dir']) / 'meta.json')['environment']
                    for row in checks[1:]:
                        meta = runner.read_json(Path(row['check_dir']) / 'meta.json')
                        self.assertEqual(meta['commands'], [command])
                        self.assertEqual(meta['environment'], dict(environment, **runner.job_scratch_environment(meta['cwd'], 'check-%d' % meta['check_id'])))
                    base_meta = runner.read_json(Path(checks[1]['check_dir']) / 'meta.json')
                    base_head = subprocess.check_output(['git', '-C', base_meta['cwd'], 'rev-parse', 'HEAD'], text=True).strip()
                    self.assertEqual(base_head, base)
                    if mode == 'base':
                        self.assertTrue(fixture.sup.check_dispatch_paused(task))
                        self.assertEqual(fixture.sup.build_candidates('codex'), [])
                        self.assertFalse(fixture.sup.claim_task(task, 'building'))
                        self.assertEqual(len(fixture.sup.check_ledger('check_repair:')), 1)
                    elif mode == 'flaky':
                        ledger = fixture.sup.status_data()['flaky_checks']
                        self.assertEqual([(r['test'], r['count']) for r in ledger], [('test_clock (suite.Clock)', 1)])
                finally:
                    fixture.tearDown()

    def test_carry_attribution_pins_incoming_main_instead_of_task_base(self):
        git, base, job, command, tree = self.attribution_fixture('base', 'carry')
        candidate = git('rev-parse', 'HEAD')
        git('checkout', '--detach', base)
        (self.work / 'fixed').touch()
        git('add', 'fixed')
        git('commit', '-qm', 'main repairs base')
        main = git('rev-parse', 'HEAD')
        git('checkout', '--detach', candidate)
        cd = self.root / 'failed-carry'
        cd.mkdir()
        runner.write_json(cd / 'meta.json', {'commands': [command], 'environment': {'CI': '1'}})
        row = {'id': 1, 'task_id': 'T1', 'kind': 'carry', 'key': main + ':' + candidate,
               'check_dir': str(cd), 'worktree': str(self.work), 'disposable': 0,
               'outcome': json.dumps({'ok': False, 'evidence': [{'rc': 1, 'tail': 'FAIL: test_clock'}]})}
        with patch.object(self.sup, 'attribution_tree', return_value=str(self.root / 'base')) as create, \
                patch.object(self.sup, 'attribution_next') as start:
            self.assertTrue(self.sup.attribute_check(row))
        self.assertEqual(create.call_args.args[1], main)
        self.assertEqual(start.call_args.args[1]['base'], main)
        self.assertEqual(start.call_args.args[1]['environment'], {'CI': '1'})

    def test_carry_candidate_failure_after_main_repairs_old_base_is_charged(self):
        git, base, job, command, tree = self.attribution_fixture('base', 'carry')
        candidate = git('rev-parse', 'HEAD')
        git('checkout', '--detach', base)
        (self.work / 'fixed').touch()
        git('add', 'fixed')
        git('commit', '-qm', 'main repairs base')
        main = git('rev-parse', 'HEAD')
        git('update-ref', 'refs/remotes/origin/main', main)
        git('checkout', '--detach', candidate)
        self.sup.cfg.checks = [[sys.executable, '-c',
                               'from pathlib import Path; import sys; '
                               'sys.exit(int(not Path("fixed").exists() or Path("src/value.py").exists()))']]
        self.sup.upd('T1', attempt=2, review_attempt=1)
        with patch.object(self.sup, 'new_tree', side_effect=tree), patch.object(self.sup, 'guard_finish'):
            self.assertEqual(self.sup.reconcile_stale(self.sup.task('T1'), main), 'checking')
            deadline = time.monotonic() + 25
            while self.sup.active_check('T1') and time.monotonic() < deadline:
                self.sup.reconcile_checks()
                time.sleep(0.02)
        self.assertIsNone(self.sup.active_check('T1'))
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha'], task['integration_attempt']), ('queued', main, 1))
        self.assertEqual((task['attempt'], task['review_attempt']), (2, 0))
        self.assertEqual(task['failures'][-1]['kind'], 'stale_merge_checks')
        self.assertEqual(self.sup.check_ledger('broken_check:'), [])
        rows = list(self.sup.db.execute('SELECT * FROM checks ORDER BY id'))
        self.assertEqual(len(rows), 3)
        meta = runner.read_json(Path(rows[1]['check_dir']) / 'meta.json')
        self.assertEqual(meta['attribution']['base'], main)
        self.assertEqual(subprocess.check_output(['git', '-C', meta['cwd'], 'rev-parse', 'HEAD'], text=True).strip(), main)

    def test_base_broken_retry_bound_survives_restart_and_truncated_failures(self):
        git, base, job, command, tree = self.attribution_fixture('base', 'carry')
        key = base + ':' + git('rev-parse', 'HEAD')
        self.sup.upd('T1', attempt=2, review_attempt=1)
        for count in (1, 2):
            self.sup.cfg.max_attempts = 2
            context = {'phase': 'base', 'base': base, 'head': git('rev-parse', 'HEAD'),
                       'command': command, 'evidence': [{'rc': 1, 'tail': 'FAIL: test_clock'}],
                       'checks': [], 'environment': self.sup.check_environment(),
                       'worktree': str(self.work), 'disposable': False}
            with patch.object(self.sup, 'spawn_check', return_value=123):
                cid = self.sup.start_check(self.sup.task('T1'), 'carry', key, str(self.work), [command],
                                           disposable=True, attribution=context)
            self.sup.check_upd(cid, state='finished', outcome={'ok': False, 'evidence': [{'rc': 1}]})
            with patch.object(self.sup, 'guard_finish'):
                result = self.sup.run_checks(self.sup.task('T1'), 'carry', key)
                self.sup.settle_checks()
            self.assertEqual(int(self.sup.setting('check_base_failures:T1')), count)
            task = self.sup.task('T1')
            self.assertEqual((task['attempt'], task['review_attempt'], task['integration_attempt'] or 0), (2, 1, 0))
            self.assertIsNone(self.sup.active_check('T1'))
            if count == 1:
                self.assertEqual(result[1][-1]['attribution'], 'base_broken')
                self.assertEqual(task['state'], 'integrating')
                self.sup.upd('T1', failures=[])
                self.sup.close()
                self.sup = runner.Supervisor(self.config)
                self.sup.init()
            else:
                self.assertIsNone(result)
                self.assertEqual(task['state'], 'blocked')
                self.assertIn('repeated base_broken', task['question'])
                self.assertEqual(self.sup.check_row(cid)['state'], 'abandoned')
                self.assertTrue(all(not failure['counted'] for failure in task['failures']))

    def test_main_repair_own_command_failure_is_counted_and_bounded(self):
        git, base, job, command, tree = self.attribution_fixture('base')
        self.sup.cfg.max_attempts = 1
        self.sup.save_check_record('check_repair_task:T1', {'category': 'base_broken', 'command': command})
        self.sup.save_check_record('broken_check:test', {'active': True, 'command': command})
        self.assertFalse(self.sup.check_dispatch_paused(self.sup.task('T1')))
        with patch.object(self.sup, 'new_tree', side_effect=tree), patch.object(self.sup, 'guard_finish'):
            self.drive_attribution(job)
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['review_attempt']), ('blocked', 1, 0))
        self.assertEqual((task['failures'][-1]['kind'], task['failures'][-1]['counted']), ('checks_failed', True))
        self.assertEqual(self.sup.job_row(job['id'])['counted'], 1)
        self.assertIsNone(self.sup.setting('check_refund:%d' % job['id']))
        self.assertEqual(len(self.sup.check_ledger('broken_check:')), 1)

    def test_attribution_setup_failure_and_moved_candidate_block_once(self):
        git, base, job = self.candidate_repo()
        for kind in ('validate', 'carry', 'integration'):
            for problem in ('dependency setup failed', 'candidate changed'):
                with self.subTest(kind=kind, problem=problem):
                    self.sup.upd('T1', state='building' if kind == 'validate' else 'integrating')
                    command = [sys.executable, '-c', 'pass']
                    context = {'phase': 'base', 'worktree': str(self.work), 'checks': [], 'head': 'moved',
                               'disposable': False, 'evidence': [{'rc': 1}], 'command': command}
                    commands = [command, command] if problem == 'dependency setup failed' else [command]
                    with patch.object(self.sup, 'spawn_check', return_value=123):
                        cid = self.sup.start_check(self.sup.task('T1'), kind, 'unit', str(self.work), commands,
                                                   job['id'], attribution=context)
                    self.sup.check_upd(cid, state='finished', outcome={
                        'ok': problem == 'candidate changed', 'evidence': [{'rc': 1}]})
                    with patch.object(self.sup, 'guard_finish'):
                        self.assertIsNone(self.sup.run_checks(self.sup.task('T1'), kind, 'unit'))
                        self.sup.settle_checks()
                    task = self.sup.task('T1')
                    self.assertEqual(task['state'], 'blocked')
                    self.assertIn(problem, task['question'])
                    self.assertEqual(task['failures'][-1]['kind'], 'check_attribution')
                    self.assertEqual(self.sup.check_row(cid)['state'], 'abandoned')
                    self.assertIsNone(self.sup.active_check('T1'))
                    self.assertIn('BLOCKED: Check attribution needs inspection', self.last_event())

    def test_fast_check_pause_normalizes_non_string_arguments(self):
        self.sup.cfg.game_check_fast = ['node', 'fast-check', 123]
        self.sup.save_check_record('broken_check:test', {'active': True, 'command': ['node', 'fast-check', '123']})
        self.assertTrue(self.sup.check_dispatch_paused(self.sup.task('T1')))

    def test_flaky_ledger_threshold_dedupes_and_excludes_identical_failure_gate(self):
        self.sup.upd('T1', state='building')
        context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': ['node', '--test'], 'checks': ['evidence'],
                   'environment': {}, 'evidence': [{'tail': 'not ok 1 - clock test', 'rc': 1}]}
        for cid in (1, 2, 2, 3):
            self.sup.record_check_attribution({'id': cid, 'kind': 'carry', 'task_id': 'T1'}, context, 'flaky')
        ledger = self.sup.check_ledger('flaky:')
        self.assertEqual(ledger[0]['test'], 'clock test')
        self.assertEqual(ledger[0]['count'], 3)
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        self.assertEqual(len(self.sup.check_ledger('check_repair:')), 1)
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM directions').fetchone()[0], 1)
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('clock test: 3 occurrences', path.read_text())

    def test_flaky_threshold_uses_24_hours_and_refund_is_idempotent(self):
        job, _ = self.job()
        self.sup.upd('T1', attempt=1)
        self.sup.job_upd(job['id'], counted=1)
        row = {'id': 1, 'kind': 'validate', 'job_id': job['id'], 'task_id': 'T1'}
        context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': ['node', '--test'], 'checks': ['evidence'],
                   'environment': {}, 'evidence': [{'tail': 'not ok 1 - clock test', 'rc': 1}]}
        with patch.object(runner, 'now', return_value=100000):
            self.sup.record_check_attribution(row, context, 'flaky')
        with patch.object(runner, 'now', return_value=200000):
            self.sup.record_check_attribution(dict(row, id=2), context, 'flaky')
            self.assertEqual(len(self.sup.check_ledger('flaky:')[0]['recent']), 1)
            self.assertFalse(self.sup.check_ledger('check_repair:'))
        self.sup.refund_check_attempt(row)
        self.sup.refund_check_attempt(row)
        self.assertEqual(self.sup.task('T1')['attempt'], 0)
        self.assertEqual(self.sup.job_row(job['id'])['counted'], 0)

    def test_broken_command_resumes_after_later_main_passes(self):
        git, base, job, command, tree = self.attribution_fixture('base')
        with patch.object(self.sup, 'new_tree', side_effect=tree) as create, patch.object(self.sup, 'guard_finish') as finish:
            self.drive_attribution(job)
            entry = self.sup.check_ledger('broken_check:')[0]
            self.sup.cfg.repo = self.work
            git('update-ref', 'refs/remotes/origin/main', base)
            self.sup.probe_broken_checks()
            self.assertFalse(self.sup.running_checks())
            git('add', 'src/value.py')
            git('commit', '-qm', 'later main')
            main = git('rev-parse', 'HEAD')
            git('update-ref', 'refs/remotes/origin/main', main)
            count = create.call_count
            with patch.object(self.sup, 'machine_admission', return_value={'deferred': True}):
                self.sup.probe_broken_checks()
            self.assertEqual(create.call_count, count)
            finish.reset_mock()
            with patch.object(self.sup, 'machine_admission', side_effect=[{'deferred': False}, {'deferred': True}]):
                self.sup.probe_broken_checks()
            self.assertIsNone(self.sup.active_check('T1'))
            self.assertEqual(self.sup.check_ledger('broken_check:')[0]['main'], base)
            self.assertEqual(finish.call_args.args[-1], 'main probe deferred')
            self.sup.probe_broken_checks()
            row = self.sup.active_check('T1')
            self.assertEqual(row['kind'], 'main_probe')
            self.wait_for_check(self.sup)
            self.assertTrue(self.sup.check_dispatch_paused(self.sup.task('T1')))
            (self.work / 'fixed').touch()
            git('add', 'fixed')
            git('commit', '-qm', 'fixed main')
            git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'))
            self.sup.probe_broken_checks()
            self.wait_for_check(self.sup)
            self.assertFalse(self.sup.check_ledger('broken_check:')[0]['active'])
            self.assertFalse(self.sup.check_dispatch_paused(self.sup.task('T1')))
            events = [r[0] for r in self.sup.db.execute('SELECT message FROM events')]
            self.assertEqual(sum(m.startswith('HEALTH: MAIN BROKEN:') for m in events), 1)

    def test_restart_follows_or_reruns_a_check_job_without_double_commit(self):
        for mode in ('follow', 'rerun'):
            with self.subTest(mode=mode):
                subprocess.run(['rm', '-rf', str(self.work), str(self.root / 'release-checks')], check=True)
                self.work.mkdir()
                self.sup.db.execute('DELETE FROM checks')
                self.sup.db.commit()
                git, base, job = self.candidate_repo()
                gate = self.gated_check()
                self.sup.reconcile_jobs()
                first = dict(self.sup.db.execute('SELECT * FROM checks').fetchone())
                check_dir = Path(first['check_dir'])
                self.sup.close()
                self.sup = runner.Supervisor(self.config).open_db()
                if mode == 'rerun':
                    deadline = time.time() + WAIT
                    while not (check_dir / 'command.json').exists() and time.time() < deadline:
                        time.sleep(0.05)
                    command = runner.read_json(check_dir / 'command.json')
                    os.killpg(first['pid'], signal.SIGKILL)
                    os.killpg(command['pid'], signal.SIGKILL)
                    os.waitpid(first['pid'], 0)
                    while runner.proc_alive(command['pid'], command['start']) and time.time() < deadline:
                        time.sleep(0.05)
                self.sup.reconcile_checks()
                self.sup.reconcile_jobs()
                rows = [dict(r) for r in self.sup.db.execute('SELECT * FROM checks ORDER BY id')]
                self.assertEqual([r['state'] for r in rows], ['running'] if mode == 'follow' else ['lost', 'running'])
                self.assertEqual(rows[-1]['reruns'], int(mode == 'rerun'))
                gate.touch()
                self.wait_for_check(self.sup)
                self.sup.reconcile_jobs()
                self.sup.reconcile_checks()
                self.sup.reconcile_jobs()
                task = self.sup.task('T1')
                self.assertEqual(task['state'], 'review_pending')
                self.assertEqual(task['attempt'], 1)
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
                self.assertEqual(task['candidate_sha'], git('rev-parse', 'HEAD'))
                self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM checks WHERE state IN ('running','finished')").fetchone()[0], 0)

    def test_resumed_task_waits_for_its_orphaned_validation_while_other_tasks_dispatch(self):
        self.candidate_repo()
        self.sup.upd('T2', depends_on=[])
        gate = self.gated_check()
        self.sup.reconcile_jobs()
        check = self.sup.active_check('T1')
        self.wait_for(lambda: (Path(check['check_dir']) / 'command.json').exists())
        self.sup.operator_task('block', 'T1', 'inspect the build')
        self.sup.reconcile_jobs()
        self.assertEqual(self.sup.live_jobs(), [])
        self.sup.resume(task_id='T1')
        launched = []

        def launch(task):
            launched.append(task['id'])
            self.sup.upd(task['id'], state='building')

        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build', side_effect=launch):
            self.assertEqual(self.sup.ready_work('codex', runner.now()), ['T2'])
            self.assertFalse(self.sup.claim_task(self.sup.task('T1'), 'building'))
            self.sup.dispatch()
            self.assertEqual(launched, ['T2'])
            gate.touch()
            self.wait_for_check(self.sup)
            self.assertIsNone(self.sup.active_check('T1'))
            self.sup.dispatch()
        self.assertEqual(launched, ['T2', 'T1'])

    def test_lease_holder_and_next_approval_check_concurrently_up_to_the_limit_with_one_check_job_per_task(self):
        sha, base = 'a' * 40, 'b' * 40
        for tid in ('T1', 'T2'):
            self.sup.upd(tid, state='approved', depends_on=[], approved_at=0, candidate_sha=sha, reviewed_sha=sha,
                         approved_sha=sha, base_sha=base, build_worktree=str(self.work), branch='candidate-' + tid,
                         last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
        self.sup.grant_integration_lease(self.sup.task('T1'), 2)
        gate = self.gated_check()
        with patch.object(self.sup, 'find_pr', return_value=None), patch.object(self.sup, 'fetch', return_value=base), \
                patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **k: sha if a[0] == 'rev-parse' else '') as git, \
                patch.object(self.sup, 'gh', return_value=(0, json.dumps({'isPrivate': True}), '')) as gh, \
                patch.object(self.sup, 'integration_tree', return_value=(str(self.work), None)), \
                patch.object(self.sup, 'guard_finish'):
            self.sup.cfg.max_check_jobs = 1
            self.sup.integrate_one()
            self.assertEqual([c['task_id'] for c in self.sup.running_checks()], ['T1'])
            self.sup.cfg.max_check_jobs = 2
            self.sup.integrate_one()
            self.sup.integrate_one()
            self.assertEqual([c['task_id'] for c in self.sup.running_checks()], ['T1', 'T2'])
            self.assertIsNone(self.sup.run_checks(self.sup.task('T1'), 'carry', 'c:d', str(self.work)))
            self.assertEqual(len(self.sup.running_checks()), 2)
            with self.assertRaises(sqlite3.IntegrityError):
                self.sup.db.execute("INSERT INTO checks(task_id, kind, key, state) VALUES ('T1', 'carry', 'x', 'running')")
            self.sup.db.rollback()
            self.assertFalse(any(c.args[1] == 'push' for c in git.call_args_list))
            gate.touch()
            self.wait_for_check(self.sup)
            while self.sup.running_checks():
                self.sup.reconcile_checks()
                time.sleep(0.05)
            self.sup.integrate_one()
        self.assertEqual(sum(c.args[:2] == ('pr', 'create') for c in gh.call_args_list), 1)
        self.assertEqual(self.sup.task('T1')['integration_phase'], 'checked')
        self.assertEqual(self.sup.active_check('T2')['state'], 'finished')

    def test_completed_command_waits_for_its_process_group_before_the_next_command(self):
        command, marker = self.descendant_command()
        command[2] = command[2].split('end = time.time()')[0]
        following = self.root / 'next-command'
        self.sup.cfg.checks = [command, [sys.executable, '-c', 'import sys; open(sys.argv[1], "w").write("ran")', str(following)]]
        self.candidate_repo()
        self.sup.reconcile_jobs()
        check = self.sup.active_check('T1')
        cd = Path(check['check_dir'])
        self.wait_for(lambda: marker.exists() and marker.read_text() and (cd / 'command.json').exists())
        identity = runner.read_json(cd / 'command.json')
        self.wait_for(lambda: not runner.proc_alive(identity['pid'], identity['start']))
        self.sup.reconcile_checks()
        self.assertEqual(self.sup.active_check('T1')['state'], 'running')
        self.assertFalse(following.exists())
        self.assertFalse((cd / 'result.json').exists())
        self.gate.touch()
        self.wait_for_check(self.sup)
        self.assertTrue(following.exists())

    def test_check_group_inspection_fails_closed_without_signalling_an_unverified_group(self):
        start = 'Mon Nov 30 12:00:00 2026'
        row = {'pid': 12345, 'proc_start': start, 'created_at': 1, 'started_at': 1, 'id': 1, 'task_id': 'T1'}
        cd = self.root / 'check-dir'
        cd.mkdir()
        with patch.object(runner, 'run_cmd', return_value=(1, '', 'ps unavailable')), \
                patch.object(runner.os, 'killpg') as kill:
            self.assertTrue(self.sup.check_alive(row, cd))
            self.sup.enforce_check_timeout(row, cd)
        kill.assert_not_called()

    def test_restart_waits_for_a_surviving_check_process_group_before_rerunning(self):
        git, base, job = self.candidate_repo()
        command, marker = self.descendant_command()
        self.sup.cfg.checks = [command]
        self.sup.cfg.max_check_jobs = 1
        self.sup.reconcile_jobs()
        first = dict(self.sup.db.execute('SELECT * FROM checks').fetchone())
        check_dir = Path(first['check_dir'])
        self.wait_for(lambda: marker.exists() and marker.read_text() and (check_dir / 'command.json').exists())
        leader = runner.read_json(check_dir / 'command.json')
        self.sup.close()
        os.killpg(first['pid'], signal.SIGKILL)
        os.waitpid(first['pid'], 0)
        os.kill(leader['pid'], signal.SIGKILL)
        self.wait_for(lambda: not runner.proc_alive(leader['pid'], leader['start']))
        self.assertTrue(runner.proc_alive(int(marker.read_text()), None))
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.cfg.max_check_jobs = 1
        self.sup.reconcile_checks()
        self.sup.reconcile_jobs()
        self.assertEqual([(r['id'], r['state']) for r in self.sup.db.execute('SELECT id, state FROM checks')],
                         [(first['id'], 'running')])
        runner.write_json(check_dir / 'result.json', {'ok': True, 'evidence': [], 'at': runner.now()})
        self.sup.reconcile_checks()
        self.assertEqual(self.sup.active_check('T1')['state'], 'running')
        (check_dir / 'result.json').unlink()
        self.gate.touch()
        self.wait_for(lambda: not runner.group_alive(leader['pid'], leader['start']))
        self.sup.reconcile_checks()
        self.assertEqual([r['state'] for r in self.sup.db.execute('SELECT state FROM checks ORDER BY id')], ['lost', 'running'])

    def test_check_timeout_is_an_uncounted_infrastructure_failure(self):
        git, base, job = self.candidate_repo()
        self.sup.cfg.checks = [[sys.executable, '-c', 'import time; time.sleep(30)']]
        self.sup.cfg.check_timeout = 0.5
        self.sup.cfg.kill_grace = 1
        self.sup.reconcile_jobs()
        row = self.wait_for_check(self.sup)
        self.assertTrue(json.loads(row['outcome'])['evidence'][-1]['timed_out'])
        self.sup.reconcile_jobs()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['infra_failures']), ('building', 1, 1))
        self.assertEqual((task['failures'][-1]['kind'], task['failures'][-1]['counted']), ('timeout', False))
        self.assertGreater(task['cooldown_until'], runner.now())
        self.assertEqual(self.sup.job_row(job['id'])['state'], 'completing')
        self.assertEqual(git('rev-list', '--count', 'HEAD'), '1')
        self.sup.reconcile_jobs()
        self.assertEqual(self.sup.running_checks(), [])
        self.sup.upd('T1', cooldown_until=0)
        self.sup.reconcile_jobs()
        self.assertEqual(len(self.sup.running_checks()), 1)
        self.wait_for_check(self.sup)
