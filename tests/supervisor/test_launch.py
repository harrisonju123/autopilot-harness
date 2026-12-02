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


class LaunchTests(SupervisorCase):
    def test_review_dependency_setup_uses_tree_scratch_and_npm_cache(self):
        sha = 'a' * 40
        self.sup.upd('T1', state='review_pending', base_sha=sha, candidate_sha=sha)
        (self.work / 'package-lock.json').write_text('{}')
        with patch.object(self.sup, 'fetch', return_value=sha), \
                patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'review-branch')), \
                patch.object(self.sup, 'git', return_value=sha), \
                patch.object(self.sup, 'tree_status', return_value=''), \
                patch.object(self.sup, 'review_prompt', return_value='prompt'), \
                patch.object(self.sup, 'spawn', return_value=123), \
                patch.object(runner, 'run_cmd', return_value=(0, '', '')) as command:
            self.sup.launch_review(self.sup.task('T1'), 'claude')
        self.assertEqual(command.call_args.args[0], [self.sup.cfg.npm, 'ci'])
        environment = command.call_args.kwargs['env']
        for name, value in runner.job_scratch_environment(self.work, 'review-setup').items():
            self.assertEqual(environment[name], value)

    def test_model_scratch_environment_is_created_for_every_job_and_reaches_provider(self):
        for kind, provider_name in (('build', 'codex'), ('review', 'claude'), ('answer', 'codex')):
            with self.subTest(kind=kind):
                jid, jd = self.sup.create_job(self.sup.task('T1'), kind, provider_name, str(self.work), 1, 'prompt', {})
                expected = str(self.work / '.runtime/tmp' / ('model-%d' % jid)) + '/'
                cache = str(self.work / '.runtime/npm-cache') + '/'
                environment = dict(TMPDIR=expected, TMP=expected, TEMP=expected, npm_config_cache=cache)
                self.assertEqual(runner.read_json(jd / 'meta.json')['environment'], environment)
                self.assertTrue(Path(expected).is_dir())
                self.assertTrue(Path(cache).is_dir())
                self.assertIn('never /tmp or /private/tmp directly', (jd / 'prompt.txt').read_text())
                with patch.object(runner.subprocess, 'Popen') as provider, patch.object(runner, 'proc_start', return_value='unit'):
                    provider.return_value.pid = 123
                    provider.return_value.wait.return_value = 0
                    self.sup.spawn(jid, jd)
                    for name, value in environment.items():
                        self.assertEqual(provider.call_args.kwargs['env'][name], value)
                    self.assertEqual(runner.cmd_exec(str(jd)), 0)
                    for name, value in environment.items():
                        self.assertEqual(provider.call_args.kwargs['env'][name], value)
                with patch.object(runner.subprocess, 'call', return_value=0) as guard, patch.object(runner, 'proc_start', return_value='unit'):
                    self.assertEqual(runner.cmd_job(str(jd)), 0)
                    for name, value in environment.items():
                        self.assertEqual(guard.call_args.kwargs['env'][name], value)

    def test_job_scratch_refuses_symlinked_components_without_writing_outside(self):
        outside = self.root / 'outside-scratch'
        outside.mkdir()
        for rel in ('.runtime', '.runtime/tmp', '.runtime/tmp/model-1', '.runtime/npm-cache'):
            with self.subTest(rel=rel):
                link = self.work / rel
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(outside, target_is_directory=True)
                with self.assertRaises(OSError):
                    runner.job_scratch_environment(self.work, 'model-1')
                self.assertEqual(list(outside.iterdir()), [])
                link.unlink()

    def test_private_task_scratch_is_created_and_exported_to_workers_and_checks(self):
        self.private_repo()
        for kind, owned in [('build', ['data/import/']), ('review', ['data/import/']), ('build', ['src/'])]:
            task = dict(self.sup.task('T1'), owned_paths=owned)
            expected = str(self.private / '.tasks/T1') + '/'
            with self.subTest(kind=kind, owned=owned):
                jid, jd = self.sup.create_job(task, kind, 'codex', str(self.work), 1, 'prompt', {})
                self.assertTrue(Path(expected).is_dir())
                self.assertEqual(json.loads((jd / 'meta.json').read_text())['private_task_dir'], expected)
                context = self.sup.private_data_context(task, kind)
                self.assertIn('Put intermediate outputs in PRIVATE_TASK_DIR', context)
                self.assertIn('only final outputs in the canonical area', context)
                with patch.object(runner.subprocess, 'Popen') as provider, patch.object(runner, 'proc_start', return_value='unit'):
                    provider.return_value.pid = 123
                    provider.return_value.wait.return_value = 0
                    self.assertEqual(runner.cmd_exec(str(jd)), 0)
                self.assertEqual(provider.call_args.kwargs['env']['PRIVATE_TASK_DIR'], expected)
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(task, 'integration', 'candidate', str(self.work), [])
        cd = Path(self.sup.check_row(cid)['check_dir'])
        self.assertEqual(json.loads((cd / 'meta.json').read_text())['environment']['PRIVATE_TASK_DIR'], expected)
        other = self.sup.private_task_environment(self.sup.task('T2'))['PRIVATE_TASK_DIR']
        self.assertNotEqual(other, expected)
        self.assertTrue(Path(other).is_dir())
        self.sup.cfg.private_data['mount_for'] = []
        jid, jd = self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', {})
        self.assertIsNone(json.loads((jd / 'meta.json').read_text())['private_task_dir'])

    def test_private_task_scratch_refuses_symlinked_root_or_task(self):
        self.private_repo()
        outside = self.root / 'canonical'
        outside.mkdir()
        scratch = self.private / '.tasks'
        scratch.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.sup.private_task_environment(self.sup.task('T1'))
        scratch.unlink()
        scratch.mkdir()
        (scratch / 'T1').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.sup.private_task_environment(self.sup.task('T1'))
        self.assertEqual(list(outside.iterdir()), [])

    def test_machine_load_defers_dispatch_once_per_episode_and_resumes(self):
        self.sup.verify_login = Mock(return_value=(True, 'ok'))
        self.sup.launch_build = Mock()
        with patch.object(runner.capacity.os, 'getloadavg', return_value=(65, 40, 30)), patch.object(runner.capacity.os, 'cpu_count', return_value=14):
            self.sup.dispatch()
            self.sup.dispatch()
            self.sup.launch_build.assert_not_called()
            self.sup.verify_login.assert_not_called()
            events = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'deferred:%'")]
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0].startswith('deferred: machine load 65.00'))
            self.assertEqual(self.sup.task('T1')['attempt'], 0)
            self.assertTrue(self.sup.status_data()['machine_admission']['deferred'])
        self.sup.dispatch()
        self.sup.launch_build.assert_called_once()
        self.assertIsNone(self.sup.setting('machine_deferred'))
        with patch.object(runner.capacity.os, 'getloadavg', return_value=(65, 0, 0)), patch.object(runner.capacity.os, 'cpu_count', return_value=14):
            self.sup.dispatch()
        count = self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'deferred: machine load%'").fetchone()[0]
        self.assertEqual(count, 2)

    def test_low_idle_dispatch_episode_survives_status_and_counts_in_digest(self):
        self.sup.verify_login = Mock(return_value=(True, 'ok'))
        self.sup.launch_build = Mock()
        with patch.object(runner.capacity, 'sample_cpu_idle', side_effect=[5, 10, 50]) as sample, \
                patch.object(runner.capacity.time, 'time', return_value=100) as clock:
            self.sup.machine_admission()
            clock.return_value = 130
            self.sup.dispatch()
            self.sup.dispatch()
            self.sup.launch_build.assert_not_called()
            self.sup.verify_login.assert_not_called()
            self.assertEqual(self.sup.task('T1')['attempt'], 0)
            before = self.sup.capacity.path.read_bytes()
            admission = self.sup.status_data()['machine_admission']
            self.assertEqual(admission['rule'], 'idle')
            self.assertEqual(admission['idle_pct'], 10)
            self.assertEqual(admission['deferral_episodes_24h'], 1)
            self.assertEqual(self.sup.capacity.path.read_bytes(), before)
            self.assertEqual(sample.call_count, 2)
            events = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'deferred:%'")]
            self.assertEqual(len(events), 1)
            self.assertIn('idle 10.0%', events[0])
            self.assertIn('load 0.00; rule idle', events[0])
            path = self.sup.write_digest()
            self.assertIn('1 machine deferral episodes', path.read_text())
            self.assertIn('idle 10.0%', path.read_text())
            clock.return_value = 160
            self.sup.dispatch()
            self.sup.launch_build.assert_called_once()
            self.assertIsNone(self.sup.setting('machine_deferred'))

    def test_answer_job_bypasses_load_and_gate_marker_at_creation(self):
        self.sup.provider_argv = Mock(return_value=['fake-answer'])
        self.sup.prepare_private_data = Mock()
        with self.sup.capacity.locked() as state:
            state['machine_max_per_provider'] = 1
        self.assertTrue(self.sup.capacity.reserve('codex', self.root / 'occupied'))
        with patch.object(runner.capacity.os, 'getloadavg', return_value=(65, 0, 0)), patch.object(runner.capacity.os, 'cpu_count', return_value=14), patch.object(runner.hostguard, 'install', return_value=self.root):
            with self.sup.capacity.gate_in_progress(os.getpid()):
                task = self.sup.task('T1')
                with self.assertRaises(runner.CapacityDeferred):
                    self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', {})
                jid, directory = self.sup.create_job(task, 'answer', 'codex', str(self.work), 1, 'prompt', {})
                self.assertEqual(self.sup.job_row(jid)['kind'], 'answer')
                self.assertEqual(self.sup.provider_capacity('codex')['machine_active_jobs'], 1)
                self.assertNotIn(str(directory), json.loads(self.sup.capacity.path.read_text())['jobs'])
                self.sup.capacity.release(directory)

    def test_private_mount_lifecycle_preserves_data_and_is_not_an_owned_change(self):
        git, base, job = self.private_repo()
        mount = self.work / 'local/private'
        self.sup.prepare_private_data(str(self.work))
        self.sup.prepare_private_data(str(self.work))
        self.assertTrue(mount.is_symlink())
        self.assertEqual(mount.resolve(), self.private.resolve())
        (mount / 'new-save').write_text('keep')
        paths = self.sup.changed_paths(str(self.work), git('rev-parse', 'HEAD'))
        self.assertEqual(paths, ['src/value.py'])
        self.assertEqual(runner.path_violations(paths, ['src/'], ['local/'], str(self.work)), [])
        self.assertNotIn('local/private', self.sup.tree_status(str(self.work)))
        def guard(*args):
            self.assertFalse(os.path.lexists(mount))
            self.assertEqual((self.private / 'new-save').read_text(), 'keep')
            return 0, 'retained', ''
        with patch.object(self.sup, 'guard_call', side_effect=guard) as finish:
            self.sup.guard_finish(self.sup.task('T1'), str(self.work), 'unit completion')
        self.assertEqual(finish.call_args.args[0], 'finish')
        self.assertTrue((self.private / 'save.json').exists())
        self.sup.prepare_private_data(str(self.work))
        self.assertTrue(mount.is_symlink())

    def test_private_mount_refuses_unignored_tracked_and_directory_only_ignore(self):
        git, base, job = self.private_repo(ignore=False)
        mount = self.work / 'local/private'
        for rule in ('', 'local/private/\n'):
            with self.subTest(rule=rule):
                (self.work / '.gitignore').write_text(rule)
                with self.assertRaisesRegex(runner.SupervisorError, 'gitignored'):
                    self.sup.prepare_private_data(str(self.work))
                self.assertFalse(os.path.lexists(mount))
        (self.work / '.gitignore').write_text('local/private\n')
        self.sup.prepare_private_data(str(self.work))
        git('add', '-f', 'local/private')
        with self.assertRaisesRegex(runner.SupervisorError, 'gitignored and untracked'):
            self.sup.prepare_private_data(str(self.work))
        self.assertIn('local/private', self.sup.changed_paths(str(self.work), base))
        self.assertTrue(runner.path_violations(['local/private'], ['src/'], ['local/'], str(self.work)))

    def test_private_mount_refuses_collisions_and_symlinked_parents_without_deleting_them(self):
        self.private_repo()
        parent = self.work / 'local'
        parent.symlink_to(self.private, target_is_directory=True)
        with self.assertRaisesRegex(runner.SupervisorError, 'unsafe.*parent'):
            self.sup.prepare_private_data(str(self.work))
        parent.unlink()
        parent.mkdir()
        mount = parent / 'private'
        for kind in ('directory', 'wrong_link'):
            with self.subTest(kind=kind):
                if kind == 'directory':
                    mount.mkdir()
                else:
                    mount.symlink_to(self.root / 'missing')
                with self.assertRaisesRegex(runner.SupervisorError, 'occupied'):
                    self.sup.prepare_private_data(str(self.work))
                with patch.object(self.sup, 'guard_call') as guard:
                    self.sup.guard_finish(self.sup.task('T1'), str(self.work), 'keep evidence')
                guard.assert_not_called()
                self.assertTrue(os.path.lexists(mount))
                self.assertIn('mount replaced', self.sup.task('T1')['retained'][-1]['guard'])
                mount.rmdir() if kind == 'directory' else mount.unlink()
        self.assertEqual((self.private / 'save.json').read_text(), '{"season": 4}')

    def test_private_data_access_is_build_only_and_matches_task_or_owned_prefixes(self):
        self.private_repo()
        directory = self.root / 'job-argv'
        for tid, owned, writable in [('DATA-42', ['src/'], True), ('T1', ['data/import/'], True),
                                     ('T1', ['src/'], False), ('T1', ['metadata/'], False)]:
            task = dict(self.sup.task('T1'), id=tid, owned_paths=owned)
            for kind in ('build', 'review'):
                allowed = writable and kind == 'build'
                with self.subTest(tid=tid, owned=owned, kind=kind):
                    context = self.sup.private_data_context(task, kind)
                    self.assertIn('writable' if allowed else 'read-only', context)
                    codex = self.sup.provider_argv('codex', kind, str(self.work), directory, {}, task)
                    self.assertEqual('--add-dir' in codex, allowed)
                    profile = next(a for a in codex if a.startswith('permissions.autopilot_private='))
                    self.assertIn('"%s"="%s"' % (self.private, 'write' if allowed else 'read'), profile)
                    self.assertIn('approval_policy="never"', codex)
                    claude = self.sup.provider_argv('claude', kind, str(self.work), directory, {}, task)
                    settings = json.loads(claude[claude.index('--settings') + 1])
                    self.assertTrue(settings['sandbox']['enabled'])
                    self.assertTrue(settings['sandbox']['failIfUnavailable'])
                    self.assertFalse(settings['sandbox']['allowUnsandboxedCommands'])
                    self.assertEqual(settings['sandbox']['filesystem']['allowWrite' if allowed else 'denyWrite'],
                                     [str(self.private)])
                    self.assertEqual('--add-dir' in claude, allowed)
                    if not allowed:
                        self.assertIn('Edit(/%s/**)' % self.private, settings['permissions']['deny'])

    def test_network_for_opens_network_only_for_matching_codex_builds(self):
        self.private_repo()
        self.sup.cfg.private_data['network_for'] = ['DATA-']
        directory = self.root / 'job-argv'
        for tid, kind, expected in [('DATA-1', 'build', True), ('DATA-1', 'review', False), ('T1', 'build', False)]:
            with self.subTest(tid=tid, kind=kind):
                task = dict(self.sup.task('T1'), id=tid, owned_paths=['src/'])
                codex = self.sup.provider_argv('codex', kind, str(self.work), directory, {}, task)
                profile = next(a for a in codex if a.startswith('permissions.autopilot_private='))
                self.assertIn('network={enabled=%s}' % ('true' if expected else 'false'), profile)

    def test_private_mount_setup_precedes_build_review_and_integration_checks(self):
        git, base, job = self.private_repo()
        task = self.sup.task('T1')
        mount = self.work / 'local/private'
        for kind in ('build', 'review'):
            with self.subTest(kind=kind):
                self.sup.create_job(task, kind, 'codex', str(self.work), 1, 'prompt', {})
                self.assertTrue(mount.is_symlink())
                runner.remove_private_mount(str(self.work), self.sup.cfg.private_data)
        sha = git('rev-parse', 'HEAD')
        with patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'main')):
            tree, failure = self.sup.integration_tree(task, sha)
        self.assertIsNone(failure)
        self.assertTrue(mount.is_symlink())
        runner.remove_private_mount(tree, self.sup.cfg.private_data)
        def spawn(cid, cd):
            self.assertTrue(mount.is_symlink())
            return 123
        with patch.object(self.sup, 'spawn_check', side_effect=spawn):
            self.sup.start_check(task, 'integration', sha, tree, [], disposable=True)

    def test_private_mount_for_scopes_mount_sandbox_and_checks_to_matching_tasks(self):
        git, base, job = self.private_repo()
        self.assertNotIn('mount_for', self.sup.cfg.private_data)
        self.assertIs(self.sup.private_data_for(dict(self.sup.task('T1'), owned_paths=['src/'])), self.sup.cfg.private_data)
        raw = json.loads(self.config.read_text())
        raw['private_data']['mount_for'] = ['F047', 'tools/import/']
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        mount = self.work / 'local/private'
        sha = git('rev-parse', 'HEAD')
        base_task = self.sup.task('T1')
        for owned, matched in [(['tools/import/pack.mjs'], True), (['src/'], False)]:
            task = dict(base_task, owned_paths=owned)
            with self.subTest(owned=owned):
                if not matched:
                    mount.parent.mkdir(exist_ok=True)
                    mount.symlink_to(self.private, target_is_directory=True)
                jid, jd = self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', {})
                self.assertEqual(mount.is_symlink(), matched)
                self.assertEqual(bool(json.loads((jd / 'meta.json').read_text())['private_data']), matched)
                self.assertEqual(bool(self.sup.private_data_context(task, 'build')), matched)
                for kind in ('build', 'review'):
                    codex = self.sup.provider_argv('codex', kind, str(self.work), jd, {}, task)
                    self.assertEqual(any(a.startswith('permissions.autopilot_private=') for a in codex), matched)
                    claude = self.sup.provider_argv('claude', kind, str(self.work), jd, {}, task)
                    self.assertEqual('--settings' in claude, matched)
                if not matched:
                    mount.symlink_to(self.private, target_is_directory=True)
                def spawn(cid, cd):
                    self.assertEqual(mount.is_symlink(), matched)
                    return 123
                with patch.object(self.sup, 'spawn_check', side_effect=spawn):
                    cid = self.sup.start_check(task, 'integration', sha, str(self.work), [])
                self.sup.check_upd(cid, state='abandoned')
                with patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'main')):
                    tree, failure = self.sup.integration_tree(task, sha)
                self.assertIsNone(failure)
                self.assertEqual(mount.is_symlink(), matched)
                runner.remove_private_mount(str(self.work), self.sup.cfg.private_data)
        mount.mkdir()
        (mount / 'project-save').write_text('own data')
        other = dict(base_task, owned_paths=['src/'])
        self.sup.prepare_private_data(str(self.work), other)
        with patch.object(self.sup, 'guard_call', return_value=(0, 'retained', '')) as guard:
            self.sup.guard_finish(other, str(self.work), 'unrelated task finished')
        self.assertEqual(guard.call_args.args[0], 'finish')
        self.assertEqual((mount / 'project-save').read_text(), 'own data')
        self.assertTrue((self.private / 'save.json').exists())

    def test_private_mount_removed_before_provider_wrapper_returns_to_guard(self):
        self.private_repo()
        task = self.sup.task('T1')
        jid, jd = self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', {})
        mount = self.work / 'local/private'
        with patch.object(runner.subprocess, 'Popen') as popen, patch.object(runner, 'proc_start', return_value='unit'):
            popen.return_value.pid = 123
            popen.return_value.wait.return_value = 0
            self.assertEqual(runner.cmd_exec(str(jd)), 0)
        self.assertFalse(os.path.lexists(mount))
        self.assertTrue((self.private / 'save.json').exists())

    def test_worker_secret_refusal_preserves_unrelated_dispatch_and_rejects_unsafe_files(self):
        secret, value = self.configure_worker_secrets()
        cfg = self.sup.cfg
        secret.chmod(0o640)
        self.assertEqual(runner.worker_secret('SERVICE_API_KEY', cfg.worker_secrets['SERVICE_API_KEY'], cfg.secret_roots),
                         ('wrong-mode', None))
        with self.assertRaisesRegex(runner.SupervisorError, 'SERVICE_API_KEY: wrong-mode'):
            self.sup.create_job(self.sup.task('T1'), 'build', 'codex', str(self.work), 1, 'prompt', runner.BUILD_SCHEMA)
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)
        runner.worker_secret_env(cfg.worker_secrets, cfg.secret_roots, self.sup.task('T2'), 'build')
        runner.worker_secret_env(cfg.worker_secrets, cfg.secret_roots, self.sup.task('T1'), 'review')
        secret.chmod(0o600)
        other_repo = self.root / 'other-repo'
        other_repo.mkdir()
        (other_repo / '.git').write_text('gitdir: elsewhere')
        for target in (cfg.repo / 'secret', cfg.worktree_root / 'tree/secret', other_repo / 'secret'):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('SERVICE_API_KEY=' + value + '\n')
            target.chmod(0o600)
            with self.subTest(target=target):
                entry = dict(cfg.worker_secrets['SERVICE_API_KEY'], file=str(target))
                self.assertEqual(runner.worker_secret('SERVICE_API_KEY', entry, cfg.secret_roots), ('missing', None))
        link = secret.with_name('link.env')
        link.symlink_to(secret)
        self.assertEqual(runner.worker_secret('SERVICE_API_KEY', {'file': str(link)}, cfg.secret_roots), ('missing', None))
        for content in ('OTHER_KEY=unused\n', 'SERVICE_API_KEY=\n', 'SERVICE_API_KEY=a\nSERVICE_API_KEY=b\n', 'SERVICE_API_KEY=a\0b'):
            secret.write_text(content)
            self.assertEqual(runner.worker_secret('SERVICE_API_KEY', {'file': str(secret)}, cfg.secret_roots), ('missing', None))

    def test_worker_secret_captured_provider_output_and_result_are_redacted_before_persistence(self):
        secret, value = self.configure_worker_secrets()
        value = 'é-fixture-\"quoted\"-key'
        secret.write_text('SERVICE_API_KEY=' + value + '\n')
        provider = self.root / 'fake-provider.py'
        provider.write_text('import json, os, sys\n'
                            'value = os.environ.get("SERVICE_API_KEY", "withheld")\n'
                            'print(value, flush=True)\nprint(value, file=sys.stderr, flush=True)\n'
                            'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", '
                            '"text": json.dumps({"summary": value})}}), flush=True)\n')
        for kind in ('build', 'review'):
            task = self.sup.task('T1')
            with self.sup.tx():
                jid, jd = self.sup.create_job(task, kind, 'codex', str(self.work), 1, 'prompt ' + value, {})
            meta = runner.read_json(jd / 'meta.json')
            self.assertNotIn(value, (jd / 'meta.json').read_text())
            self.assertNotIn(value, (jd / 'prompt.txt').read_text())
            self.assertNotIn('-o', meta['argv'])
            meta['argv'] = [sys.executable, str(provider)]
            runner.write_json(jd / 'meta.json', meta)
            with patch.object(runner, 'proc_start', return_value='fixture-start'):
                self.assertEqual(runner.cmd_exec(str(jd)), 0, (jd / 'stderr.log').read_text())
            expected = '[REDACTED]' if kind == 'build' else 'withheld'
            self.assertEqual((jd / 'stdout.log').read_text().splitlines()[0], expected)
            self.assertEqual((jd / 'stderr.log').read_text().strip(), expected)
            self.assertEqual(runner.read_json(jd / 'result.json'), {'summary': expected})
            self.assertNotIn(value, ''.join(path.read_text() for path in jd.iterdir() if path.is_file()))

    def test_lost_setup_and_dispatch_claims_record_new_worktrees(self):
        self.sup.upd('T2', depends_on=[])
        for kind in ('build', 'review'):
            for stage in ('setup', 'dispatch'):
                with self.subTest(kind=kind, stage=stage):
                    sha = 'a' * 40
                    self.sup.upd('T1', state='queued' if kind == 'build' else 'review_pending',
                                 build_worktree=None, base_sha=None, candidate_sha=sha)
                    tree = self.root / ('tree-%s-%s' % (kind, stage))
                    tree.mkdir()
                    def intervene():
                        self.sup.operator_task('block', 'T1', 'inspect claim')
                    def new_tree(*args):
                        if stage == 'setup':
                            intervene()
                        return str(tree), 'candidate'
                    def prompt(*args):
                        if stage == 'dispatch':
                            intervene()
                        return 'prompt'
                    with patch.object(self.sup, 'fetch'), patch.object(self.sup, 'new_tree', side_effect=new_tree), \
                            patch.object(self.sup, 'git', return_value=sha), \
                            patch.object(self.sup, 'tree_status', return_value=''), \
                            patch.object(self.sup, 'build_prompt', side_effect=prompt), \
                            patch.object(self.sup, 'review_prompt', side_effect=prompt), \
                            patch.object(self.sup, 'spawn') as spawn:
                        if kind == 'build':
                            self.sup.launch_build(self.sup.task('T1'))
                        else:
                            self.sup.launch_review(self.sup.task('T1'), 'claude')
                    spawn.assert_not_called()
                    task = self.sup.task('T1')
                    self.assertEqual(task['state'], 'blocked')
                    self.assertIn(str(tree), [r['path'] for r in task['retained']])
                    self.assertIn('guard finish', self.sup.db.execute(
                        'SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()[0])

    def test_identical_infrastructure_errors_block_before_the_limit_but_timeouts_do_not(self):
        for kind in ('prepare_build', 'timeout'):
            with self.subTest(kind=kind):
                self.sup.upd('T1', failures=[], infra_failures=0, state='queued', question=None)
                for _ in range(2):
                    self.sup.infra_failure(self.sup.task('T1'), kind, 'tool failed (1)')
                self.assertEqual(self.sup.task('T1')['state'], 'blocked' if kind == 'prepare_build' else 'queued')
                self.assertEqual(self.sup.task('T1')['infra_failures'], 2)

    def test_live_provider_is_not_assigned_another_job(self):
        job, directory = self.job(state='running')
        self.sup.job_upd(job['id'], pid=111, proc_start='outer')
        runner.write_json(directory / 'provider.json', {'pid': 222, 'start': 'inner'})
        with patch.object(runner, 'proc_alive', side_effect=lambda pid, start: pid == 222),\
                patch.object(runner, 'processes_matching', return_value=[]),\
                patch.object(self.sup, 'launch_build') as launch:
            self.sup.reconcile_jobs()
            self.sup.dispatch()
            launch.assert_not_called()
        self.assertEqual(len(self.sup.live_jobs('codex')), 1)
        self.assertEqual(self.sup.task('T1')['state'], 'building')

    def test_repairs_and_escalations_never_use_fallback_capacity(self):
        self.job(state='running')
        self.sup.upd('T2', depends_on=[])
        for evidence in ({'attempt': 1}, {'base_sha': 'a' * 40}, {'candidate_sha': 'b' * 40},
                         {'build_worktree': str(self.work)}, {'escalation': {'from': 'claude', 'to': 'codex'}}):
            with self.subTest(evidence=evidence):
                self.sup.upd('T2', attempt=0, base_sha=None, candidate_sha=None, build_worktree=None, escalation=None)
                self.sup.upd('T2', **evidence)
                with patch.object(self.sup, 'launch_build') as launch:
                    self.sup.dispatch()
                launch.assert_not_called()
                self.assertEqual(self.sup.task('T2')['provider'], 'codex')
        self.sup.upd('T2', escalation=None)
        self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,created_at) VALUES ('T2','build','codex','finished',1)")
        self.sup.db.commit()
        with patch.object(self.sup, 'launch_build') as launch:
            self.sup.dispatch()
        launch.assert_not_called()

    def test_final_machine_claim_refuses_race_without_attempt_or_infrastructure_failure(self):
        with self.sup.capacity.locked() as state:
            state['machine_max_per_provider'] = 1
        self.assertTrue(self.sup.provider_has_capacity('codex'))
        self.assertTrue(self.sup.capacity.reserve('codex', self.root / 'other-job'))
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'provider_has_capacity', return_value=True), \
                patch.object(self.sup, 'fetch'), patch.object(self.sup, 'git', return_value='b' * 40), \
                patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'branch')), \
                patch.object(self.sup, 'build_prompt', return_value='prompt'), patch.object(self.sup, 'spawn') as spawn:
            self.sup.dispatch()
        spawn.assert_not_called()
        self.assertEqual(self.sup.live_jobs(), [])
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['infra_failures']), ('queued', 0, 0))
        self.assertFalse(task['failures'])
        self.sup.capacity.release(self.root / 'other-job')
        with self.sup.tx():
            self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', runner.BUILD_SCHEMA)

    def test_main_conflict_is_resolved_in_the_same_tree_without_spending_build_attempts(self):
        git, base, candidate, main = self.conflicting_candidate()
        self.sup.reconcile_stale(self.sup.task('T1'), main)
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['integration_attempt']), ('queued', 3, 1))
        self.assertEqual((task['build_worktree'], task['branch'], task['candidate_sha']),
                         (str(self.work), 'autopilot/t1-b1', candidate))
        self.assertEqual(task['conflict']['files'], ['src/shared.py'])
        self.assertEqual(git('rev-parse', 'HEAD'), candidate)
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
        self.assertIn('merge conflict with main %s in 1 files: ["src/shared.py"]' % main[:12],
                      [e['message'] for e in self.sup.status_data()['events']][-1])

        with patch.object(self.sup, 'fetch', return_value=main), patch.object(self.sup, 'spawn', return_value=4242):
            self.sup.launch_build(self.sup.task('T1'))
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha'], task['candidate_sha']), ('building', main, candidate))
        self.assertEqual(git('rev-parse', 'MERGE_HEAD'), main)
        job = self.sup.job_row(task['conflict']['job'])
        prompt = (Path(job['job_dir']) / 'prompt.txt').read_text()
        for text in ('merge origin/main (%s)' % main, 'preserving the intent of both sides', '- src/shared.py'):
            self.assertIn(text, prompt)

        self.complete_build(job['id'])
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['failures'][-1]['kind']), ('queued', 3, 'unresolved_conflict'))
        with patch.object(self.sup, 'fetch', return_value=main), patch.object(self.sup, 'spawn', return_value=4243):
            self.sup.launch_build(self.sup.task('T1'))
        self.assertEqual(git('rev-parse', 'MERGE_HEAD'), main)
        (self.work / 'src/shared.py').write_text('A = 1\nB = "main"\nC = "task"\n')
        self.complete_build(self.sup.task('T1')['conflict']['job'])

        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['conflict']['state']), ('review_pending', 3, 'resolved'))
        merge = task['candidate_sha']
        self.assertEqual(git('rev-list', '--parents', '-n', '1', merge).split()[1:], [candidate, main])
        self.assertEqual(git('diff', '--name-only', main, merge).split(), ['src/shared.py', 'src/task.py'])
        prompt = self.sup.review_prompt(task, 'claude', str(self.work))
        self.assertIn('CHANGE SINCE THE PREVIOUS APPROVAL: conflict resolution', prompt)
        self.assertIn('++C = "task"', prompt)
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('- Main conflicts T1: 1 rounds; src/shared.py', path.read_text())

    def test_jobs_run_with_the_state_dir_host_guard_unless_disabled(self):
        task = self.sup.task('T1')
        jid, directory = self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', runner.BUILD_SCHEMA)
        meta = runner.read_json(directory / 'meta.json')
        guard = Path(meta['host_guard'])
        self.assertEqual(guard, (self.sup.state_dir / 'hostguard').resolve())
        self.assertTrue(os.access(guard / 'bin' / 'open', os.X_OK))
        self.assertEqual([p.name for p in self.work.iterdir()], ['.runtime'])
        meta['argv'] = ['/usr/bin/env']
        runner.write_json(directory / 'meta.json', meta)
        self.assertEqual(runner.cmd_exec(directory), 0)
        env = dict(line.split('=', 1) for line in (directory / 'stdout.log').read_text().splitlines() if '=' in line)
        self.assertEqual(env['PATH'].split(':')[0], str(guard / 'bin'))
        self.assertEqual(env['ZDOTDIR'], str(guard / 'zsh'))
        self.sup.cfg.host_guard = False
        jid, directory = self.sup.create_job(task, 'build', 'codex', str(self.work), 1, 'prompt', runner.BUILD_SCHEMA)
        self.assertIsNone(runner.read_json(directory / 'meta.json')['host_guard'])
        raw = json.loads(self.config.read_text())
        raw['host_guard'] = 'off'
        self.config.write_text(json.dumps(raw))
        with self.assertRaises(runner.SupervisorError):
            runner.Config(self.config)

    def test_main_sync_conflict_immediately_queues_owner_repair_with_files(self):
        base, candidate, main = self.repair_repo(conflict=True)
        self.sup.fetch()
        self.sup.upd('T1', state='review_pending', attempt=2, findings=[])
        self.sup.sync_task_trees()
        self.drain_main_sync()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['attempt'], task['integration_attempt']), ('queued', 2, 1))
        self.assertEqual(task['conflict']['files'], ['src/value.py'])
        self.assertEqual(task['conflict']['main'], main)
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
        self.assertIsNone(self.sup.refresh_merge_head(self.work))
        with patch.object(self.sup, 'spawn', return_value=123):
            self.sup.launch_build(task)
        self.assertEqual(self.sup.refresh_merge_head(self.work), main)
        job = self.sup.live_jobs()[0]
        self.assertIn('src/value.py', (Path(job['job_dir']) / 'prompt.txt').read_text())

    def test_reused_build_without_a_candidate_waits_for_current_main(self):
        base, candidate, main = self.repair_repo()
        self.sup.upd('T1', candidate_sha=None, approved_sha=None, reviewed_sha=None, findings=[], failures=[])
        with patch.object(self.sup, 'spawn', return_value=123) as spawn:
            self.sup.launch_build(self.sup.task('T1'))
            spawn.assert_not_called()
            self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
            self.drain_main_sync()
            self.sup.launch_build(self.sup.task('T1'))
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha']), ('building', main))
        self.assertTrue(self.sup.is_ancestor(self.work, main, 'HEAD'))
        job = self.sup.live_jobs()[0]
        self.assertEqual(job['base_sha'], main)

    def test_repair_refresh_conflict_aborts_and_dispatches_with_file_evidence(self):
        base, candidate, main = self.repair_repo(conflict=True)
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual((task['base_sha'], task['candidate_sha']), (main, candidate))
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
        self.assertEqual(self.sup.unmerged_paths(self.work), ['src/value.py'])
        self.assertEqual(self.sup.refresh_merge_head(self.work), main)
        prompt = (Path(self.sup.live_jobs()[0]['job_dir']) / 'prompt.txt').read_text()
        self.assertIn('CONFLICT', prompt)
        self.assertIn(main, prompt)
        self.assertIn('src/value.py', prompt)
        self.assertIsNone(self.sup.setting('refresh_conflicts:T1'))
        self.assertNotIn('Conflict evidence', self.sup.build_prompt(task))

    def test_private_mount_uses_ignore_rule_from_refreshed_repair_base(self):
        base, candidate, main = self.repair_repo()
        repo = self.sup.cfg.repo
        (repo / '.gitignore').write_text('/local/private\n')
        self.repair_git(repo, 'add', '.gitignore')
        self.repair_git(repo, 'commit', '-m', 'ignore private mount')
        main = self.repair_git(repo, 'rev-parse', 'HEAD')
        private = self.root.resolve() / 'persistent'
        private.mkdir()
        self.sup.cfg.private_data = {'path': str(private), 'mount': 'local/private', 'writable_for': []}
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'building')
        self.assertEqual(task['base_sha'], main)
        self.assertEqual((self.work / 'local/private').resolve(), private)
        self.assertTrue((self.work / 'local/private').is_symlink())
        self.assertEqual(self.repair_git(self.work, 'status', '--porcelain'), '')
        prompt = (Path(self.sup.live_jobs()[0]['job_dir']) / 'prompt.txt').read_text()
        self.assertIn('read-only', prompt)

    def test_repair_refresh_preserves_hidden_edits_by_blocking(self):
        base, candidate, main = self.repair_repo()
        path = self.work / 'src/value.py'
        for mode in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(mode=mode):
                self.sup.upd('T1', state='queued', question=None)
                self.repair_git(self.work, 'update-index', '--' + mode, 'src/value.py')
                path.write_text('VALUE = 3\n')
                index = self.repair_git(self.work, 'show', ':src/value.py')
                content = path.read_bytes()
                with patch.object(self.sup, 'spawn') as spawn:
                    self.launch_synced_build()
                spawn.assert_not_called()
                self.assertEqual(self.sup.task('T1')['state'], 'blocked')
                self.assertEqual(self.sup.task('T1')['base_sha'], base)
                self.assertEqual(self.repair_git(self.work, 'show', ':src/value.py'), index)
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
                self.repair_git(self.work, 'update-index', '--no-assume-unchanged', '--no-skip-worktree', 'src/value.py')
                self.repair_git(self.work, 'reset', '--hard', candidate)

    def test_dirty_repair_conflict_abort_restores_worker_edits_across_restart(self):
        base, candidate, main = self.repair_repo(conflict=True)
        (self.work / 'src/new.py').write_text('NEW = 1\n')
        (self.work / 'tools/autopilot.py').write_text('RETAINED_WORKER_EDIT = 1\n')
        working = self.sup.refresh_working_state(self.work)
        original = self.sup.git
        def interrupt(wt, *args, **kwargs):
            result = original(wt, *args, **kwargs)
            if args[:2] == ('merge', '--abort'):
                raise SystemExit('restart after abort before clearing intent')
            return result
        with patch.object(self.sup, 'git', side_effect=interrupt), self.assertRaises(SystemExit):
            self.sup.refresh_build_base(self.sup.task('T1'), main)
        self.assertIsNone(self.sup.refresh_merge_head(self.work))
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha'], task['candidate_sha']), ('blocked', main, candidate))
        self.assertEqual(self.sup.refresh_working_state(self.work), working)
        self.assertEqual(task['conflict']['files'], ['src/value.py'])
        self.assertIn('tracked modifications', task['question'])

    def test_dirty_repair_recovers_recorded_merge_without_staging_worker_edits(self):
        base, candidate, main = self.repair_repo()
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        (self.work / 'src/new.py').write_text('NEW = 1\n')
        working = self.sup.refresh_working_state(self.work)
        original = self.sup.git
        def interrupt(wt, *args, **kwargs):
            result = original(wt, *args, **kwargs)
            if args[:2] == ('update-ref', 'HEAD'):
                raise SystemExit('restart with dirty repair merge recorded')
            return result
        with patch.object(self.sup, 'git', side_effect=interrupt), self.assertRaises(SystemExit):
            self.sup.refresh_build_base(self.sup.task('T1'), main)
        merged = self.repair_git(self.work, 'rev-parse', 'HEAD')
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha'], task['candidate_sha']), ('building', main, merged))
        self.assertEqual(self.sup.refresh_working_state(self.work), working)
        self.assertEqual(self.repair_git(self.work, 'show', 'HEAD:src/value.py'), 'VALUE = 2')
        self.assertEqual(self.repair_git(self.work, 'diff', '--cached'), '')
        self.assertIsNone(self.sup.refresh_merge_head(self.work))

    def test_repair_refresh_defers_staged_edits_and_retries_when_index_is_clean(self):
        base, candidate, main = self.repair_repo()
        path = self.work / 'src/value.py'
        for working in ('VALUE = 4\n', 'VALUE = 2\n'):
            with self.subTest(working=working):
                self.sup.upd('T1', state='queued', base_sha=base, candidate_sha=candidate)
                path.write_text('VALUE = 3\n')
                self.repair_git(self.work, 'add', 'src/value.py')
                path.write_text(working)
                with patch.object(self.sup, 'spawn', return_value=123):
                    self.launch_synced_build()
                task = self.sup.task('T1')
                self.assertEqual((task['state'], task['base_sha'], task['candidate_sha']), ('blocked', base, candidate))
                self.assertEqual(path.read_text(), working)
                self.assertEqual(self.repair_git(self.work, 'show', ':src/value.py'), 'VALUE = 3')
                self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
                self.assertFalse(self.sup.live_jobs())
                self.assertIn('refresh deferred', task['question'])
                self.assertIn(main, task['question'])
                self.assertIsNotNone(self.sup.setting('refresh_deferred:T1'))
                self.assertFalse(self.sup.setting('build_refresh:T1'))
                self.repair_git(self.work, 'reset', '--hard', candidate)
        self.sup.upd('T1', state='queued')
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        self.assertEqual(self.sup.task('T1')['base_sha'], main)
        prompt = (Path(self.sup.live_jobs()[0]['job_dir']) / 'prompt.txt').read_text()
        self.assertNotIn('refresh deferred', prompt)

    def test_repair_refresh_defers_overlapping_unstaged_edit_without_mutation(self):
        base, candidate, main = self.repair_repo(conflict=True)
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        before = self.repair_git(self.work, 'status', '--porcelain')
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['base_sha'], task['candidate_sha']), ('blocked', base, candidate))
        self.assertEqual(self.repair_git(self.work, 'status', '--porcelain'), before)
        self.assertEqual((self.work / 'src/value.py').read_text(), 'VALUE = 3\n')
        self.assertIsNone(self.sup.refresh_merge_head(self.work))
        self.assertFalse(self.sup.live_jobs())
        self.assertIn('worker edits preserved', task['question'])

    def test_repair_refresh_preserves_clean_worker_descendant(self):
        base, candidate, main = self.repair_repo()
        (self.work / 'src/value.py').write_text('VALUE = 3\n')
        self.repair_git(self.work, 'commit', '-am', 'failed worker descendant')
        descendant = self.repair_git(self.work, 'rev-parse', 'HEAD')
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'building')
        self.assertEqual(task['base_sha'], main)
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD^1'), descendant)
        self.assertEqual((self.work / 'src/value.py').read_text(), 'VALUE = 3\n')

    def test_repair_refresh_does_not_trust_worker_merge_trailer(self):
        base, candidate, main = self.repair_repo()
        self.repair_git(self.work, 'checkout', '--detach', base)
        (self.work / 'tools/autopilot.py').write_text('WORKER = 1\n')
        self.repair_git(self.work, 'commit', '-am', 'worker protected edit')
        forged_main = self.repair_git(self.work, 'rev-parse', 'HEAD')
        self.repair_git(self.work, 'checkout', '--detach', candidate)
        self.repair_git(self.work, 'merge', '--no-ff', forged_main, '-m', 'Autopilot-Refresh: T1')
        forged = self.repair_git(self.work, 'rev-parse', 'HEAD')
        with patch.object(self.sup, 'spawn') as spawn:
            self.launch_synced_build()
        spawn.assert_not_called()
        task = self.sup.task('T1')
        self.assertEqual((task['base_sha'], task['candidate_sha']), (base, candidate))
        self.assertIn('ownership', task['question'])
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), forged)

    def test_interrupted_conflict_refresh_restores_tree_before_repair_dispatch(self):
        base, candidate, main = self.repair_repo(conflict=True)
        original = self.sup.git
        def interrupt(wt, *args, **kwargs):
            result = original(wt, *args, **kwargs)
            if args[:3] == ('merge', '--no-ff', '--no-commit'):
                raise SystemExit('restart before abort')
            return result
        with patch.object(self.sup, 'git', side_effect=interrupt), self.assertRaises(SystemExit):
            self.sup.refresh_build_base(self.sup.task('T1'), main)
        self.assertEqual(self.sup.refresh_merge_head(self.work), main)
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        with patch.object(self.sup, 'spawn', return_value=123):
            self.launch_synced_build()
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        self.assertEqual(self.sup.refresh_merge_head(self.work), main)
        self.assertEqual(self.sup.unmerged_paths(self.work), ['src/value.py'])
        prompt = (Path(self.sup.live_jobs()[0]['job_dir']) / 'prompt.txt').read_text()
        self.assertIn('src/value.py', prompt)

    def test_repair_refresh_blocks_active_rebase_and_unmerged_index(self):
        base, candidate, main = self.repair_repo()
        subprocess.run(['git', '-C', str(self.work), 'rebase', '--exec', 'false', 'HEAD~1'],
                       capture_output=True, text=True, check=False)
        self.assertEqual(self.sup.build_git_operation(self.work), 'rebase-merge')
        with patch.object(self.sup, 'spawn') as spawn:
            self.launch_synced_build()
        spawn.assert_not_called()
        self.assertIn('rebase-merge', self.sup.task('T1')['question'])
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), candidate)
        self.repair_git(self.work, 'rebase', '--abort')
        self.sup.upd('T1', state='queued', question=None)
        (self.sup.cfg.repo / 'src/value.py').write_text('VALUE = 9\n')
        self.repair_git(self.sup.cfg.repo, 'commit', '-am', 'conflicting main')
        conflicting = self.repair_git(self.sup.cfg.repo, 'rev-parse', 'HEAD')
        self.repair_git(self.work, 'read-tree', '-m', base, candidate, conflicting)
        self.assertTrue(self.repair_git(self.work, 'ls-files', '-u'))
        with patch.object(self.sup, 'spawn') as spawn:
            self.launch_synced_build()
        spawn.assert_not_called()
        self.assertIn('unmerged index', self.sup.task('T1')['question'])

    def test_repair_refresh_recovery_requires_recorded_commit_and_fetched_main_parent(self):
        base, candidate, main = self.repair_repo()
        original = self.sup.git
        def interrupt(wt, *args, **kwargs):
            result = original(wt, *args, **kwargs)
            if args[:2] == ('update-ref', 'HEAD'):
                raise SystemExit('restart before recording refreshed base')
            return result
        with patch.object(self.sup, 'git', side_effect=interrupt), self.assertRaises(SystemExit):
            self.sup.refresh_build_base(self.sup.task('T1'), main)
        recorded = self.repair_git(self.work, 'rev-parse', 'HEAD')
        self.repair_git(self.work, 'merge', '--quit')
        tree = self.repair_git(self.work, 'rev-parse', 'HEAD^{tree}')
        forged = self.repair_git(self.work, 'commit-tree', tree, '-p', candidate, '-p', main,
                                 '-m', 'Autopilot-Refresh: T1')
        self.repair_git(self.work, 'update-ref', 'HEAD', forged)
        with patch.object(self.sup, 'spawn') as spawn:
            self.launch_synced_build()
        spawn.assert_not_called()
        self.assertEqual(self.sup.task('T1')['base_sha'], base)
        self.assertIn('HEAD differs from durable intent', self.sup.task('T1')['question'])
        self.repair_git(self.work, 'update-ref', 'HEAD', recorded)
        self.sup.upd('T1', state='queued', question=None)
        self.repair_git(self.sup.cfg.repo, 'reset', '--hard', base)
        (self.sup.cfg.repo / 'tools/autopilot.py').write_text('REWRITTEN_MAIN = 1\n')
        self.repair_git(self.sup.cfg.repo, 'commit', '-am', 'rewritten main')
        with patch.object(self.sup, 'spawn') as spawn:
            self.launch_synced_build()
        spawn.assert_not_called()
        self.assertEqual(self.sup.task('T1')['base_sha'], base)
        self.assertEqual(self.repair_git(self.work, 'rev-parse', 'HEAD'), recorded)
        self.assertIn('does not match durable supervisor intent', self.sup.task('T1')['question'])

    def test_split_build_inherits_only_its_owned_candidate_changes(self):
        def git(*args):
            return self.sup.git(self.work, *args).strip()
        git('init', '-q')
        git('config', 'user.email', 'unit@example.invalid')
        git('config', 'user.name', 'Unit')
        (self.work / 'src').mkdir()
        for name in ('a.py', 'b.py'):
            (self.work / 'src' / name).write_text('before\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD')
        for name in ('a.py', 'b.py'):
            (self.work / 'src' / name).write_text('candidate\n')
        git('add', '.')
        git('commit', '-qm', 'candidate')
        candidate = git('rev-parse', 'HEAD')
        git('checkout', '--detach', base)
        self.sup.cfg.repo = self.work
        self.sup.upd('T2', state='superseded', candidate_sha=candidate, base_sha=base, superseded_by=['T1'])
        self.sup.upd('T1', owned_paths=['src/a.py'], candidate_dependency={'task': 'T2', 'sha': candidate, 'base': base})
        self.assertTrue(self.sup.deps_done(self.sup.task('T1')))
        real_git = self.sup.git
        def dispatch_git(cwd, *args, **kwargs):
            if args == ('rev-parse', 'origin/main'):
                return base
            return real_git(cwd, *args, **kwargs)
        with patch.object(self.sup, 'fetch'), patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'child')), \
                patch.object(self.sup, 'git', side_effect=dispatch_git), patch.object(self.sup, 'spawn', return_value=123):
            self.sup.launch_build(self.sup.task('T1'))
        self.assertEqual((self.work / 'src/a.py').read_text(), 'candidate\n')
        self.assertEqual((self.work / 'src/b.py').read_text(), 'before\n')
        self.assertEqual(git('diff', '--name-only', base), 'src/a.py')
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        self.sup.upd('T2', candidate_sha='f' * 40)
        self.assertFalse(self.sup.deps_done(self.sup.task('T1')))

    def test_conflicting_pinned_candidate_is_ported_instead_of_blocking(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.email', 'unit@example.invalid')
        git('config', 'user.name', 'Unit')
        (self.work / 'src').mkdir()
        (self.work / 'src/a.py').write_text('before\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD')
        (self.work / 'src/a.py').write_text('candidate\n')
        git('commit', '-qam', 'candidate')
        candidate = git('rev-parse', 'HEAD')
        git('checkout', '-q', '--detach', base)
        (self.work / 'src/a.py').write_text('main moved\n')
        git('commit', '-qam', 'main')
        main = git('rev-parse', 'HEAD')
        self.sup.cfg.repo = self.work
        self.sup.upd('T2', state='superseded', candidate_sha=candidate, base_sha=base, superseded_by=['T1'])
        self.sup.upd('T1', owned_paths=['src/a.py'], candidate_dependency={'task': 'T2', 'sha': candidate, 'base': base})
        real_git = self.sup.git
        def dispatch_git(cwd, *args, **kwargs):
            if args == ('rev-parse', 'origin/main'):
                return main
            return real_git(cwd, *args, **kwargs)
        with patch.object(self.sup, 'fetch'), patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'child')), \
                patch.object(self.sup, 'git', side_effect=dispatch_git), patch.object(self.sup, 'spawn', return_value=123):
            self.sup.launch_build(self.sup.task('T1'))
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'building')
        self.assertEqual((self.work / 'src/a.py').read_text(), 'main moved\n')
        self.assertEqual(git('status', '--porcelain'), '')
        port = [f for f in task['failures'] if f['kind'] == 'pinned_port']
        self.assertEqual(len(port), 1)
        self.assertTrue(list((self.sup.state_dir / 'split-ports').glob('T1-*.patch')))

    def test_attribution_carry_and_integration_preserve_attempts(self):
        for kind in ('carry', 'integration'):
            for mode, ok in [('base', False), ('flaky', True), ('candidate', False)]:
                with self.subTest(kind=kind, mode=mode):
                    fixture = SupervisorCase('runTest')
                    fixture.setUp()
                    try:
                        git, base, job, command, tree = fixture.attribution_fixture(mode, kind)
                        fixture.sup.upd('T1', attempt=2, review_attempt=1)
                        with patch.object(fixture.sup, 'new_tree', side_effect=tree), \
                                patch.object(fixture.sup, 'guard_finish'), patch.object(fixture.sup, 'settle_check'):
                            result = fixture.drive_attribution(job, kind)
                        self.assertEqual(result[0], ok)
                        self.assertEqual(fixture.sup.task('T1')['attempt'], 2)
                        self.assertEqual(fixture.sup.task('T1')['review_attempt'], 1)
                        if mode == 'base':
                            self.assertEqual(result[1][-1]['attribution'], 'base_broken')
                    finally:
                        fixture.tearDown()

    def test_flaky_continues_remaining_checks_and_survives_restart(self):
        git, base, job, command, tree = self.attribution_fixture('flaky')
        marker = self.root / 'remaining'
        self.sup.cfg.checks.append([sys.executable, '-c', 'from pathlib import Path; import sys; Path(sys.argv[1]).touch()', str(marker)])
        with patch.object(self.sup, 'new_tree', side_effect=tree), patch.object(self.sup, 'guard_finish'):
            self.sup.process_completion(job, self.sup.task('T1'), Path(job['job_dir']))
            self.wait_for_check(self.sup)
            self.sup.process_completion(self.sup.job_row(job['id']), self.sup.task('T1'), Path(job['job_dir']))
            cfg = self.sup.cfg
            self.sup.close()
            self.sup = runner.Supervisor(self.config).open_db()
            self.sup.cfg = cfg
            self.drive_attribution(job)
        self.assertTrue(marker.exists())
        self.assertEqual(self.sup.task('T1')['state'], 'review_pending')
        self.assertEqual(self.sup.task('T1')['attempt'], 0)

    def test_flaky_then_candidate_failure_still_spends_one_attempt(self):
        git, base, job, command, tree = self.attribution_fixture('flaky')
        self.sup.cfg.checks.append([sys.executable, '-c',
                                    'from pathlib import Path; import sys; sys.exit(int(Path("src/value.py").exists()))'])
        with patch.object(self.sup, 'new_tree', side_effect=tree), patch.object(self.sup, 'guard_finish'):
            self.drive_attribution(job)
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'queued')
        self.assertEqual(task['attempt'], 1)
        self.assertEqual([e['kind'] for e in task['failures']], ['flaky', 'checks_failed'])

    def test_flaky_retry_that_mutates_candidate_still_spends_attempt(self):
        git, base, job, command, tree = self.attribution_fixture('flaky')
        self.sup.cfg.checks.append([sys.executable, '-c',
                                   'from pathlib import Path; Path("src/value.py").write_text("changed")'])
        with patch.object(self.sup, 'new_tree', side_effect=tree), patch.object(self.sup, 'guard_finish'):
            self.drive_attribution(job)
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'queued')
        self.assertEqual(task['attempt'], 1)
        self.assertEqual(task['failures'][-1]['kind'], 'checks_mutated')
