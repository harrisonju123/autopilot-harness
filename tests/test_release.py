import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS = Path(__file__).resolve().parents[1] / 'harness'
sys.path.insert(0, str(HARNESS))
import release
import replay

ORIGINAL_WATCH = release.watch


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-release-')
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'config', 'user.name', 'Unit')
        git(self.repo, 'config', 'user.email', 'unit@example.invalid')
        (self.repo / 'harness').mkdir()
        (self.repo / 'harness/autopilot.py').write_text('VERSION = 1\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'v1')
        self.state = self.root / 'state'
        self.state.mkdir()
        db = sqlite3.connect(self.state / 'autopilot.sqlite3')
        db.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, at REAL, task_id TEXT, message TEXT)')
        db.commit()
        db.close()
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'service_label': 'test.label', 'state_dir': str(self.state)}))

    def tearDown(self):
        self.tmp.cleanup()

    def beat(self, at):
        (self.state / 'heartbeat.json').write_text(json.dumps({'at': at, 'pid': __import__('os').getpid()}))

    def release_pair(self):
        first = release.build(self.repo, 'HEAD', self.home)
        (self.repo / 'harness/autopilot.py').write_text('VERSION = 2\n')
        git(self.repo, 'commit', '-qam', 'v2')
        second = release.build(self.repo, 'HEAD', self.home)
        return first, second

    def test_promotion_requires_a_passing_gate(self):
        first, _ = self.release_pair()
        with self.assertRaises(release.ReleaseError):
            release.promote(first, [self.config], root=self.home)

    def test_failed_canary_rolls_back_to_the_previous_release(self):
        first, second = self.release_pair()
        release.swap(first, self.home)
        ledger = release.load_ledger(self.home)
        ledger['gates'][second] = {'passed': True, 'at': 0}
        release.save_ledger(ledger, self.home)
        def unhealthy(configs, since, seconds):
            db = sqlite3.connect(self.state / 'autopilot.sqlite3')
            db.execute("INSERT INTO events(at, message) VALUES (?, 'tick error: boom')", (since + 1,))
            db.commit()
            db.close()
            self.beat(since + 1)
            return ORIGINAL_WATCH(configs, since, 0, poll=0, sleep=lambda s: None)
        with patch.object(release, 'kickstart', return_value=0) as kick, patch.object(release, 'watch', side_effect=unhealthy):
            ok, detail = release.promote(second, [self.config], canary_seconds=0, root=self.home)
        self.assertFalse(ok)
        self.assertIn('tick errors', detail[str(self.config)])
        self.assertEqual(release.current_name(self.home), first)
        self.assertEqual(kick.call_count, 2)
        self.assertEqual(release.load_ledger(self.home)['history'][-1]['result'], 'rolled_back')

    def test_healthy_canary_promotes_and_rollback_restores(self):
        first, second = self.release_pair()
        release.swap(first, self.home)
        ledger = release.load_ledger(self.home)
        ledger['gates'][second] = {'passed': True, 'at': 0}
        release.save_ledger(ledger, self.home)
        def healthy(configs, since, seconds):
            self.beat(since + 1)
            return ORIGINAL_WATCH(configs, since, 0, poll=0, sleep=lambda s: None)
        with patch.object(release, 'kickstart', return_value=0), patch.object(release, 'watch', side_effect=healthy):
            ok, _ = release.promote(second, [self.config], canary_seconds=0, root=self.home)
        self.assertTrue(ok)
        self.assertEqual(release.current_name(self.home), second)
        with patch.object(release, 'kickstart', return_value=0):
            self.assertEqual(release.rollback([self.config], root=self.home), first)
        self.assertEqual(release.current_name(self.home), first)

    def test_project_gate_blames_only_a_candidate_that_breaks_a_passing_main(self):
        candidate, base = Path('/candidate'), Path('/base')
        def preflight(outcomes):
            runs = {key: list(value) if isinstance(value, list) else [value] for key, value in outcomes.items()}
            return lambda release_dir, config: ((runs[release_dir].pop(0) if len(runs[release_dir]) > 1 else runs[release_dir][0]),
                                                'tail %s' % release_dir)
        cases = [({candidate: 0}, base, 'pass', None),
                 ({candidate: [1, 0]}, base, 'pass-on-retry', None),
                 ({candidate: 1, base: 0}, base, 'candidate-breaks-project', 0),
                 ({candidate: 1, base: 1}, base, 'main-already-failing', 1),
                 ({candidate: 1}, None, 'fail', None)]
        for outcomes, base_dir, verdict, base_rc in cases:
            result = release.project_gate(candidate, base_dir, self.config, preflight(outcomes))
            self.assertEqual(result['verdict'], verdict)
            self.assertEqual(result['base_rc'], base_rc)

    def test_scratch_config_isolates_state_and_keeps_tasks_file(self):
        raw = json.loads(self.config.read_text())
        raw.update(tasks_file='tasks.json', mac_notifications=True)
        self.config.write_text(json.dumps(raw))
        scratch = self.root / 'scratch'
        scratch.mkdir()
        copy = json.loads(release.scratch_config(self.config, scratch).read_text())
        self.assertEqual(copy['state_dir'], str(scratch / 'state'))
        self.assertEqual(copy['tasks_file'], str((self.root / 'tasks.json').resolve()))
        self.assertFalse(copy['mac_notifications'])
        self.assertEqual(json.loads(self.config.read_text())['state_dir'], str(self.state))


class ReplayTests(unittest.TestCase):
    def test_compare_reports_changed_classification(self):
        base = {'1': {'kind': 'ok', 'verdict': 'approve'}, '2': {'kind': 'ok'}}
        cand = {'1': {'kind': 'ok', 'verdict': 'revise'}, '2': {'kind': 'ok'}}
        self.assertEqual([d['job'] for d in replay.compare(base, cand)], [1])

    def test_summary_keeps_only_decision_fields(self):
        out = {'kind': 'ok', 'result': {'verdict': 'approve', 'reviewed_sha': 'a' * 40, 'findings': [{}, {}], 'summary': 'x'}}
        self.assertEqual(replay.summarize(out), {'kind': 'ok', 'status': None, 'verdict': 'approve',
                                                 'reviewed_sha': 'a' * 40, 'findings': 2})


if __name__ == '__main__':
    unittest.main()
