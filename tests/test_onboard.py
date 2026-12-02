import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('onboard', Path(__file__).resolve().parents[1] / 'harness/onboard.py')
onboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(onboard)


class OnboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-onboard-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.repo = self.root / 'Sample Project'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '--quiet', '--template=', str(self.repo)], check=True, capture_output=True)
        self.output = io.StringIO()
        self.errors = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(Path, 'home', return_value=self.home).start()
        patch.object(onboard.shutil, 'which', side_effect=lambda name: str(self.root / 'bin' / name)).start()
        self.doctor = patch.object(onboard.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)).start()

    def run_onboard(self, result=0):
        self.doctor.return_value = subprocess.CompletedProcess([], result)
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.errors):
            return onboard.main(['--repo', str(self.repo), '--github', 'owner/sample-project'])

    def config(self):
        return json.loads((self.repo / 'autopilot/config.json').read_text())

    def test_python_repo_writes_isolated_config_and_only_runs_doctor(self):
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/test_sample.py').write_text('import unittest\n')
        (self.repo / 'AGENTS.md').write_text('Project rules\n')
        self.assertEqual(self.run_onboard(), 0)
        config = self.config()
        self.assertEqual(config['project'], 'sample-project')
        self.assertEqual(config['repo'], str(self.repo.resolve()))
        self.assertEqual(config['github_repo'], 'owner/sample-project')
        self.assertEqual(config['state_dir'], str(self.home / 'Library/Application Support/Autopilot/sample-project'))
        self.assertTrue(Path(config['state_dir']).is_dir())
        self.assertFalse((Path(config['state_dir']) / 'autopilot.sqlite3').exists())
        self.assertEqual(config['worktree_root'], str(self.root / 'sample-project-worktrees'))
        self.assertEqual(config['service_label'], 'com.autopilot.sample-project')
        self.assertEqual(config['heartbeat_label'], 'com.autopilot.sample-project.heartbeat')
        self.assertEqual(config['checks'], [['python3', '-m', 'unittest', 'discover', '-s', 'tests', '-v']])
        self.assertIsNone(config['game_check'])
        self.assertNotIn('planner', config)
        self.assertNotIn('bundle', config)
        self.assertEqual(config['billing'], 'subscription-login-only')
        self.assertIs(config['api_fallback'], False)
        self.assertEqual(config['protected_paths'], ['autopilot/', 'AGENTS.md'])
        self.assertEqual(config['worker_docs'], ['AGENTS.md'])
        self.assertEqual(set(config['providers']), {'codex', 'claude'})
        self.assertEqual(json.loads((self.repo / 'autopilot/tasks.json').read_text()), [])
        path = str(self.repo / 'autopilot/config.json')
        self.doctor.assert_called_once_with(
            [sys.executable, str(onboard.HARNESS / 'autopilot.py'), '--config', path, 'doctor'],
            cwd=self.repo.resolve(), timeout=600)
        commands = [shlex.split(line) for line in self.output.getvalue().splitlines()
                    if line.startswith(shlex.quote(sys.executable) + ' ')]
        self.assertEqual(commands, [
            [sys.executable, str(onboard.HARNESS / 'local_service.py'), '--config', path, 'start'],
            [sys.executable, str(onboard.HARNESS / 'heartbeat.py'), '--config', path, 'install'],
        ])
        self.assertFalse((self.home / 'Library/LaunchAgents').exists())

    def test_node_repo_prefers_check_script_and_keeps_lockfile_install_in_game_check_path(self):
        (self.repo / 'package.json').write_text(json.dumps({'scripts': {'check': 'node check.js', 'test': 'node test.js'}}))
        (self.repo / 'package-lock.json').write_text('{}')
        self.assertEqual(self.run_onboard(), 0)
        self.assertEqual(self.config()['game_check'], ['npm', 'run', 'check'])
        self.assertEqual(self.config()['checks'], [])
        self.assertEqual(self.doctor.call_count, 1)

    def test_node_fallback_scripts_and_missing_script_keep_required_gate(self):
        for scripts, expected in (({'test': 'node test.js', 'build': 'tsc'}, 'test'),
                                  ({'lint': 'eslint .', 'build': 'tsc'}, 'lint'),
                                  ({'build': 'tsc'}, 'build'), ({}, 'check')):
            with self.subTest(scripts=scripts):
                (self.repo / 'package.json').write_text(json.dumps({'scripts': scripts}))
                checks, game_check, warnings = onboard.detect_checks(self.repo)
                self.assertEqual(game_check, ['npm', 'run', expected])
                self.assertEqual(bool(warnings), not scripts)

    def test_pytest_and_mixed_repo_preserve_both_check_types(self):
        (self.repo / 'pyproject.toml').write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
        (self.repo / 'package.json').write_text('{"scripts": {"check": "tsc"}}')
        self.assertEqual(self.run_onboard(), 0)
        self.assertEqual(self.config()['checks'], [['python3', '-m', 'pytest']])
        self.assertEqual(self.config()['game_check'], ['npm', 'run', 'check'])

    def test_existing_config_or_tasks_refuses_without_partial_writes(self):
        folder = self.repo / 'autopilot'
        folder.mkdir()
        for name in ('config.json', 'tasks.json'):
            with self.subTest(name=name):
                existing = folder / name
                existing.write_text('operator content\n')
                self.assertEqual(self.run_onboard(), 2)
                self.assertEqual(existing.read_text(), 'operator content\n')
                self.assertEqual(list(folder.iterdir()), [existing])
                self.doctor.assert_not_called()
                existing.unlink()
        self.assertFalse((self.home / 'Library').exists())

    def test_symlinked_directory_and_dangling_config_refuse(self):
        folder = self.repo / 'autopilot'
        outside = self.root / 'outside'
        outside.mkdir()
        folder.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.run_onboard(), 2)
        self.assertEqual(list(outside.iterdir()), [])
        folder.unlink()
        folder.mkdir()
        config = folder / 'config.json'
        config.symlink_to(outside / 'missing')
        self.assertEqual(self.run_onboard(), 2)
        self.assertTrue(config.is_symlink())
        self.assertFalse((folder / 'tasks.json').exists())
        self.doctor.assert_not_called()

    def test_doctor_failure_retains_files_and_prints_install_commands(self):
        self.assertEqual(self.run_onboard(result=1), 1)
        self.assertTrue((self.repo / 'autopilot/config.json').is_file())
        self.assertTrue((self.repo / 'autopilot/tasks.json').is_file())
        output = self.output.getvalue()
        self.assertIn('Doctor failed.', output)
        self.assertIn('local_service.py', output)
        self.assertIn('heartbeat.py', output)
        self.assertIn('empty starter queue will fail doctor', output)
        self.doctor.assert_called_once()

    def test_invalid_package_does_not_write_starter_files(self):
        (self.repo / 'package.json').write_text('{broken')
        self.assertEqual(self.run_onboard(), 2)
        self.assertFalse((self.repo / 'autopilot').exists())
        self.doctor.assert_not_called()

    def test_existing_state_database_is_not_reused(self):
        state = self.home / 'Library/Application Support/Autopilot/sample-project'
        state.mkdir(parents=True)
        (state / 'autopilot.sqlite3').write_text('existing state')
        self.assertEqual(self.run_onboard(), 2)
        self.assertFalse((self.repo / 'autopilot').exists())
        self.assertEqual((state / 'autopilot.sqlite3').read_text(), 'existing state')
        self.doctor.assert_not_called()


if __name__ == '__main__':
    unittest.main()
