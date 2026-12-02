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

spec = importlib.util.spec_from_file_location('football_autopilot', Path(__file__).resolve().parents[1] / 'harness/autopilot.py')
if spec is not None:
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)


class DeclaredScopeTests(unittest.TestCase):
    def test_artifacts_beside_an_owned_document_are_accepted_without_declaration(self):
        owned = ['apps/web/src/game/', 'docs/playtests/your-game.md']
        paths = ['docs/playtests/your-game/pro-final.png', 'docs/playtests/your-game/pro.json', 'docs/other/x.png']
        hard, undeclared, accepted = runner.declared_scope(paths, owned, [], [], {})
        self.assertEqual(hard, [])
        self.assertEqual(undeclared, ['docs/other/x.png'])
        self.assertEqual(sorted(a['path'] for a in accepted), paths[:2])


class PrimarySyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-primary-sync-')
        self.root = Path(self.tmp.name).resolve()
        home = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'autopilot-home')})
        home.start()
        self.addCleanup(home.stop)
        self.remote, self.seed, self.primary = self.root / 'remote.git', self.root / 'seed', self.root / 'primary'
        subprocess.check_call(['git', 'init', '-q', '--bare', '-b', 'main', str(self.remote)])
        subprocess.check_call(['git', 'clone', '-q', str(self.remote), str(self.seed)], stderr=subprocess.DEVNULL)
        self.raw = {
            'project': 'unit', 'repo': str(self.primary), 'github_repo': 'owner/unit', 'base_branch': 'main',
            'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'), 'guard': '/bin/true',
            'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False}
        self.tasks = [{'id': 'T1', 'title': 'A focused task', 'provider': 'codex', 'depends_on': [],
                       'owned_paths': ['src/'], 'acceptance': ['A meaningful behavior works.']}]
        self.push(self.raw, self.tasks)
        subprocess.check_call(['git', 'clone', '-q', str(self.remote), str(self.primary)])
        self.sup = runner.Supervisor(self.primary / 'autopilot/config.json')
        self.sup.init()

    def tearDown(self):
        self.sup.close()
        self.tmp.cleanup()

    def git(self, repo, *args):
        return subprocess.check_output(['git', '-C', str(repo), '-c', 'user.name=Unit', '-c',
                                        'user.email=unit@example.invalid', *args], text=True).strip()

    def push(self, raw, tasks):
        (self.seed / 'autopilot').mkdir(exist_ok=True)
        (self.seed / 'autopilot/config.json').write_text(json.dumps(raw, indent=1))
        (self.seed / 'autopilot/tasks.json').write_text(json.dumps(tasks, indent=1))
        self.git(self.seed, 'add', '-A')
        self.git(self.seed, 'commit', '-qm', 'operator change')
        self.git(self.seed, 'push', '-q', 'origin', 'HEAD:main')
        return self.git(self.seed, 'rev-parse', 'HEAD')

    def events(self, text):
        return [r[0] for r in self.sup.db.execute('SELECT message FROM events ORDER BY id') if text in r[0]]

    def sync(self):
        self.sup._sync_next = 0
        self.sup.sync_tick()

    def test_merged_task_change_reloads_without_operator_action(self):
        sha = self.push(self.raw, self.tasks + [dict(self.tasks[0], id='T2', title='Merged elsewhere')])
        self.sync()
        self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), sha)
        self.assertEqual(self.sup.task('T2')['state'], 'queued')
        self.assertEqual(len(self.events('primary checkout fast-forwarded')), 1)
        self.assertIsNone(self.sup.restart_keys)

    def test_dirty_primary_is_left_untouched_with_one_event(self):
        before = self.git(self.primary, 'rev-parse', 'HEAD')
        tasks_file = self.primary / 'autopilot/tasks.json'
        tasks_file.write_text(tasks_file.read_text() + '\n')
        sha = self.push(self.raw, self.tasks + [dict(self.tasks[0], id='T2', title='Merged elsewhere')])
        self.sync()
        self.sync()
        self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), before)
        self.assertTrue(tasks_file.read_text().endswith(']\n'))
        self.assertIsNone(self.sup.task('T2'))
        self.assertEqual(len(self.events('operator changes')), 1)
        self.git(self.primary, 'checkout', '-q', '--', 'autopilot/tasks.json')
        self.sync()
        self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), sha)
        self.assertEqual(self.sup.task('T2')['state'], 'queued')
        self.assertEqual(len(self.events('primary checkout sync resumed')), 1)

    def test_other_branch_incident_survives_an_up_to_date_base(self):
        sha = self.push(self.raw, self.tasks + [dict(self.tasks[0], id='T2', title='Merged elsewhere')])
        self.git(self.primary, 'checkout', '-q', '-b', 'operator')
        self.sync()
        self.git(self.primary, 'fetch', '-q', 'origin')
        self.git(self.primary, 'branch', '-f', 'main', sha)
        self.sync()
        self.assertEqual(self.git(self.primary, 'branch', '--show-current'), 'operator')
        self.assertEqual(len(self.events('not main')), 1)
        self.assertEqual(self.events('primary checkout sync resumed'), [])
        self.assertEqual(self.sup.setting('primary_sync_incident'), 'branch:operator')

    def test_config_change_restarts_only_at_a_safe_point(self):
        self.push(dict(self.raw, fetch_interval_seconds=-1), self.tasks)
        self.sync()
        self.assertEqual(len(self.events('CONFIG: change rejected')), 1)
        self.assertFalse(self.sup.restart_due())
        self.push(dict(self.raw, poll_seconds=5, max_attempts=4), self.tasks)
        self.sup.upd('T1', state='integrating', integration_phase='merge_requested')
        self.sync()
        self.sync()
        self.assertEqual(self.events('CONFIG: changed keys'),
                         ['CONFIG: changed keys max_attempts, poll_seconds; supervisor restarts at the next safe point'])
        self.assertFalse(self.sup.restart_due())
        self.sup.upd('T1', state='done', integration_phase='merged')
        self.assertTrue(self.sup.restart_due())
        self.sup._sync_next = 0
        with patch.object(self.sup, 'tick', side_effect=IndexError('bad check')), patch.object(self.sup, 'health_tick'), \
                patch.object(self.sup, 'live_jobs', return_value=[]), \
                patch.object(signal, 'signal'):
            self.assertEqual(runner.run_loop(self.sup, False), runner.RESTART_EXIT)
        self.assertEqual(len(self.events('supervisor restarting for config change')), 1)
        self.assertEqual(len(self.events('CONFIG: changed keys')), 1)


if __name__ == '__main__':
    unittest.main()
