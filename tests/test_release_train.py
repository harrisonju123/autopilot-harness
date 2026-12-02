import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS = Path(__file__).resolve().parents[1] / 'harness'
sys.path.insert(0, str(HARNESS))
import release_train


class FakeRelease:
    def __init__(self, current='aaaaaaaaaaaa'):
        self.current = current
        self.calls = []
        self.gate_report = {'passed': True, 'tests': {'rc': 0}, 'replay': {}, 'baseline': current}
        self.canary = 'ok'
        self.swap_works = True
        self.history = []
        self.during_gate = None

    def current_name(self, root=None):
        return self.current

    def load_ledger(self, root=None):
        return {'history': list(self.history)}

    def service_labels(self, config):
        return 'label:' + Path(config).stem, None

    def kickstart(self, label):
        self.calls.append(('kickstart', label))
        return 0

    def swap(self, name, root=None):
        self.calls.append(('swap', name))
        if self.swap_works:
            self.current = name

    def build(self, repo, ref, root=None):
        self.calls.append(('build', ref))
        return ref[:12]

    def gate(self, name, configs, accept_diffs=0, root=None, marker_fd=None):
        self.calls.append(('gate', name, list(configs), accept_diffs))
        if self.during_gate:
            self.during_gate()
        if isinstance(self.gate_report, Exception):
            raise self.gate_report
        return dict(self.gate_report)

    def promote(self, name, configs, canary_seconds=600, root=None):
        self.calls.append(('promote', name, canary_seconds))
        previous, self.current = self.current, name
        if self.canary == 'raise':
            raise RuntimeError('canary monitor crashed')
        if self.canary == 'fail':
            self.current = previous
            return False, {'note': 'fake'}
        return True, {'note': 'fake'}


class ReleaseTrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-train-')
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.configs = []
        for project in ('football', 'selfhost'):
            state = self.root / project
            (state / 'digests').mkdir(parents=True)
            config = self.root / ('%s.json' % project)
            config.write_text(json.dumps({'state_dir': str(state), 'service_label': 'test.%s' % project}))
            self.configs.append(str(config))
        release_train.config_path().write_text(json.dumps({'enabled': True, 'repo': str(self.root / 'repo'),
                                                           'configs': self.configs, 'canary_seconds': 30}))
        self.rel = FakeRelease()
        self.head = 'b' * 40
        self.now = 100000.0
        self.notes = []
        self.running = []

    def run_train(self, **extra):
        args = dict(rel=self.rel, head=lambda: self.head, is_ancestor=lambda older, newer: False,
                    promotions=lambda: list(self.running), notify=lambda text, title=None: self.notes.append(text),
                    clock=lambda: self.now, pid=10 ** 7, gate=self.rel.gate)
        args.update(extra)
        return release_train.run_once(**args)

    def kinds(self):
        return [c[0] for c in self.rel.calls]

    def actions(self):
        return [e['action'] for e in release_train.read_log(self.root)]

    def test_new_main_commit_is_built_gated_and_promoted_once(self):
        self.assertEqual(self.run_train(), 'promoted bbbbbbbbbbbb')
        self.assertEqual(self.kinds(), ['build', 'gate', 'promote'])
        self.assertEqual(self.rel.calls[1][2:], (self.configs, 0))
        self.assertEqual(self.rel.calls[2], ('promote', 'bbbbbbbbbbbb', 30))
        self.assertEqual(self.actions(), ['built', 'gate', 'canary started', 'promoted'])
        self.assertNotIn('canary', release_train.read_json(release_train.state_path(self.root), {}))
        self.now += 7200
        self.assertEqual(self.run_train(), 'current')
        self.assertEqual(len(self.rel.calls), 3)
        self.assertEqual(self.notes, [])

    def test_failing_gate_holds_without_retry_until_main_changes(self):
        self.rel.gate_report = {'passed': False, 'tests': {'rc': 1}, 'replay': {}}
        self.assertTrue(self.run_train().startswith('held'))
        self.assertEqual(self.kinds(), ['build', 'gate'])
        self.assertEqual(len(self.notes), 1)
        self.assertLessEqual(len(self.notes[0]), release_train.NOTIFY_LIMIT)
        report = release_train.read_log(self.root)[-1]['report']
        head = 'HEALTH: release train held bbbbbbbbbbbb'
        if len(head + '; report ' + report) <= release_train.NOTIFY_LIMIT:
            self.assertTrue(self.notes[0].startswith(head))
        else:
            self.assertEqual(self.notes[0], ('HEALTH: train held; report ' + report)[-release_train.NOTIFY_LIMIT:])
        self.assertIn(report, self.notes[0])
        self.assertTrue(Path(report).is_file())
        self.now += 7200
        self.assertEqual(self.run_train(), 'held')
        self.assertEqual(self.kinds(), ['build', 'gate'])
        self.assertEqual(len(self.notes), 1)
        self.rel.gate_report = {'passed': True, 'tests': {'rc': 0}, 'replay': {}}
        self.head = 'c' * 40
        self.assertEqual(self.run_train(), 'promoted cccccccccccc')
        self.assertIn('hold cleared', self.actions())

    def test_any_replay_difference_holds_even_without_a_baseline(self):
        self.rel.gate_report = {'passed': True, 'tests': {'rc': 0}, 'baseline': None, 'difference_total': 0,
                                'replay': {'x': {'difference_count': 1, 'crashes': []}}}
        self.assertIn('1 replay differences', self.run_train())
        self.assertNotIn('promote', self.kinds())

    def test_failed_canary_holds_and_notifies(self):
        self.rel.canary = 'fail'
        self.assertIn('canary failed', self.run_train())
        self.assertEqual(self.actions()[-3:], ['restore', 'rolled back', 'held'])
        self.assertEqual(self.rel.current, 'aaaaaaaaaaaa')
        self.assertEqual(len(self.notes), 1)
        self.now += 7200
        self.assertEqual(self.run_train(), 'held')
        self.assertEqual(self.kinds().count('promote'), 1)

    def test_at_most_one_promotion_per_hour(self):
        self.rel.history = [{'at': self.now - 1800, 'result': 'promoted'}]
        self.assertEqual(self.run_train(), 'waiting: promotion interval limit')
        self.assertEqual(self.run_train(), 'waiting: promotion interval limit')
        self.assertEqual(self.rel.calls, [])
        self.assertEqual(self.actions(), ['waiting'])
        self.now += 1801
        self.assertEqual(self.run_train(), 'promoted bbbbbbbbbbbb')
        self.head = 'c' * 40
        self.now += 60
        self.assertEqual(self.run_train(), 'waiting: promotion interval limit')
        self.assertEqual(self.kinds().count('build'), 1)

    def test_no_promotion_while_a_canary_is_running(self):
        release_train.write_json(release_train.state_path(self.root),
                                 {'canary': {'pid': os.getpid(), 'release': 'a' * 12, 'at': self.now - 60}})
        self.assertEqual(self.run_train(), 'waiting: canary running')
        self.assertEqual(self.rel.calls, [])
        release_train.write_json(release_train.state_path(self.root), {})
        self.running = ['python3 harness/release.py promote dddddddddddd --config x']
        self.assertEqual(self.run_train(), 'waiting: canary running')
        self.assertEqual(self.rel.calls, [])
        self.running = []
        with open(self.root / 'release-train.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.run_train(), 'another train run is active')
        self.assertEqual(self.rel.calls, [])
        self.assertEqual(self.run_train(), 'promoted bbbbbbbbbbbb')

    def test_interrupted_canary_restores_previous_and_holds(self):
        self.rel.current = 'b' * 12
        release_train.write_json(release_train.state_path(self.root),
                                 {'canary': {'pid': 2 ** 22 + 12345, 'sha': self.head, 'release': 'b' * 12,
                                             'previous': 'a' * 12, 'at': self.now - 60}})
        self.assertIn('interrupted', self.run_train())
        self.assertEqual(self.rel.current, 'a' * 12)
        self.assertEqual(self.run_train(), 'held')
        self.assertNotIn('promote', self.kinds())
        self.assertEqual(len(self.notes), 1)

    def test_interrupted_canary_preserves_a_newer_current_release(self):
        self.rel.current = 'c' * 12
        self.rel.history = [{'at': self.now - 60, 'release': 'b' * 12, 'result': 'promoted'},
                            {'at': self.now - 30, 'release': 'c' * 12, 'result': 'promoted'}]
        release_train.write_json(release_train.state_path(self.root),
                                 {'canary': {'pid': 2 ** 22 + 12345, 'sha': self.head, 'release': 'b' * 12,
                                             'previous': 'a' * 12, 'at': self.now - 60}})
        self.assertIn('reconcile', self.run_train())
        self.assertEqual(self.rel.current, 'c' * 12)
        self.assertNotIn('swap', self.kinds())
        self.assertNotIn('kickstart', self.kinds())
        self.assertEqual(self.actions(), ['preserved', 'held'])
        self.assertEqual(len(self.notes), 1)
        report = json.loads(Path(release_train.read_log(self.root)[-1]['report']).read_text())
        self.assertEqual(report['current'], 'c' * 12)
        self.now += 7200
        self.assertEqual(self.run_train(), 'held')
        self.assertEqual(self.rel.calls, [])

    def test_promote_exception_after_swap_restores_previous_before_claiming_rollback(self):
        self.rel.canary = 'raise'
        result = self.run_train()
        self.assertIn('promote raised RuntimeError', result)
        self.assertIn('current restored to aaaaaaaaaaaa', result)
        self.assertEqual(self.rel.current, 'aaaaaaaaaaaa')
        self.assertIn(('swap', 'aaaaaaaaaaaa'), self.rel.calls)
        self.assertEqual(self.kinds().count('kickstart'), 2)
        self.now += 7200
        self.assertEqual(self.run_train(), 'held')

    def test_unconfirmed_restore_keeps_recovery_evidence_and_stops_the_train(self):
        self.rel.canary = 'raise'
        self.rel.swap_works = False
        self.assertIn('could not be restored', self.run_train())
        state = release_train.read_json(release_train.state_path(self.root), {})
        self.assertEqual(state['recovery']['previous'], 'a' * 12)
        self.assertNotIn('rolled back', self.actions())
        self.head = 'c' * 40
        self.now += 7200
        self.assertEqual(self.run_train(), 'held: recovery needed')
        self.assertEqual(self.kinds().count('build'), 1)
        self.rel.current, self.rel.canary, self.rel.swap_works = 'a' * 12, 'ok', True
        self.assertEqual(self.run_train(), 'promoted cccccccccccc')
        self.assertIn('recovery cleared', self.actions())

    def test_gate_exception_retries_with_an_error_report(self):
        self.rel.gate_report = TimeoutError('gate timed out')
        self.assertIn('gate error backoff', self.run_train())
        state = release_train.read_json(release_train.state_path(self.root), {})
        self.assertNotIn('hold', state)
        report = state['gate_retry']['report']
        data = json.loads(Path(report).read_text())
        self.assertEqual(data['stage'], 'gate')
        self.assertIn('gate timed out', data['error'])
        self.assertEqual(self.notes, [])

    def test_gate_timeouts_retry_same_commit_three_times_before_holding(self):
        self.rel.gate_report = TimeoutError('gate timed out')
        original = self.head
        for errors in range(1, 4):
            self.assertEqual(self.run_train(), 'waiting: gate error backoff')
            state = release_train.read_json(release_train.state_path(self.root), {})
            self.assertEqual(state['gate_retry']['errors'], errors)
            self.assertEqual(state['gate_retry']['sha'], original)
            self.assertNotIn('hold', state)
            before = len(self.rel.calls)
            self.head = 'c' * 40
            self.assertEqual(self.run_train(), 'waiting: gate error backoff')
            self.assertEqual(len(self.rel.calls), before)
            self.now += 300
        self.assertIn('gate error after 3 retries', self.run_train())
        self.assertEqual(self.kinds().count('build'), 1)
        self.assertEqual([c[1] for c in self.rel.calls if c[0] == 'gate'], [original[:12]] * 4)
        self.assertEqual(len(self.notes), 1)
        self.assertFalse((self.root / 'gate-in-progress.json').exists())

    def test_gate_retry_can_pass_without_new_main_and_marker_is_active_only_during_gate(self):
        def inspect():
            marker = json.loads((self.root / 'gate-in-progress.json').read_text())
            self.assertEqual(marker['pid'], 10 ** 7)
            view = release_train.capacity.Capacity(self.root).admission()
            self.assertTrue(view['deferred'])
            self.assertIn('release gate', view['reason'])
            self.assertFalse(release_train.capacity.Capacity(self.root).admission(essential=True)['deferred'])
        self.rel.during_gate = inspect
        self.rel.gate_report = OSError('temporary gate error')
        self.run_train()
        self.rel.gate_report = {'passed': True, 'tests': {'rc': 0}, 'replay': {}}
        self.now += 300
        self.assertEqual(self.run_train(), 'promoted bbbbbbbbbbbb')
        self.assertEqual(self.kinds().count('build'), 1)
        state = release_train.read_json(release_train.state_path(self.root), {})
        self.assertNotIn('gate_retry', state)
        self.assertFalse((self.root / 'gate-in-progress.json').exists())

    def test_replay_command_error_retries_but_replay_difference_holds(self):
        self.rel.gate_report = {'passed': False, 'tests': {'rc': 0},
                                'replay': {'x': {'error': 'unavailable', 'crashes': ['unparseable']}}}
        self.assertEqual(self.run_train(), 'waiting: gate error backoff')
        self.now += 300
        self.rel.gate_report['replay']['x']['difference_count'] = 1
        self.assertIn('1 replay differences', self.run_train())
        self.assertNotIn('gate_retry', release_train.read_json(release_train.state_path(self.root), {}))

    def test_test_failure_during_retry_holds_immediately(self):
        self.rel.gate_report = TimeoutError('timed out')
        self.run_train()
        self.now += 300
        self.rel.gate_report = {'passed': False, 'tests': {'rc': 1}, 'replay': {}}
        self.assertIn('gate failed (tests rc 1', self.run_train())
        self.assertEqual(self.kinds().count('gate'), 2)
        state = release_train.read_json(release_train.state_path(self.root), {})
        self.assertNotIn('gate_retry', state)
        self.assertIn('hold', state)

    def test_gate_command_uses_nice_and_preserves_failure_report(self):
        report = {'passed': False, 'tests': {'rc': 1}, 'replay': {}}
        result = release_train.subprocess.CompletedProcess([], 1, json.dumps(report), '')
        with patch.object(release_train.subprocess, 'run', return_value=result) as run:
            self.assertEqual(release_train.run_gate('b' * 12, self.configs, root=self.root, marker_fd=43), report)
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ['nice', '-n', '10', sys.executable])
        self.assertEqual(run.call_args.kwargs['pass_fds'], (43,))
        self.assertEqual(command.count('--config'), 2)
        self.assertIn('--accept-diffs', command)
        self.assertEqual(run.call_args.kwargs['env']['AUTOPILOT_HOME'], str(self.root))

    def test_notification_keeps_the_full_report_path_within_the_limit(self):
        report = str(Path.home() / 'Library/Application Support/Autopilot/release-train-reports'
                     / 'bbbbbbbbbbbb-1764534000.json')
        text = release_train.notification('b' * 12, 'gate failed (tests rc 0, 1 replay differences)', report)
        self.assertLessEqual(len(text), 200)
        self.assertTrue(text.startswith('HEALTH: release train held bbbbbbbbbbbb'))
        self.assertTrue(text.endswith(report))

    def test_zero_interval_promotes_right_after_a_previous_promotion(self):
        release_train.config_path().write_text(json.dumps({'enabled': True, 'repo': str(self.root / 'repo'),
                                                           'configs': self.configs, 'canary_seconds': 30,
                                                           'min_promotion_interval_seconds': 0}))
        self.rel.history.append({'at': self.now - 60, 'result': 'promoted'})
        self.run_train()
        self.assertIn('promote', self.kinds())

    def test_promotion_recorded_during_gate_blocks_this_promotion(self):
        self.rel.during_gate = lambda: self.rel.history.append({'at': self.now, 'result': 'promoted'})
        self.assertEqual(self.run_train(), 'waiting: promotion interval limit')
        self.assertNotIn('promote', self.kinds())

    def test_digest_section_lists_every_action_and_refreshes(self):
        digests = [Path(json.loads(Path(c).read_text())['state_dir']) / 'digests' / 'digest-2026-11-30.md'
                   for c in self.configs]
        for path in digests:
            path.write_text('# Autopilot digest\nWindow: 1970-01-01 00:00:00 to 2026-11-30 07:00:00\n\n## Needs you\n- nothing\n')
        self.rel.history = [{'at': self.now - 1800, 'result': 'promoted'}]
        with patch.object(release_train.time, 'strftime', side_effect=lambda fmt, *a: '2026-11-30'
                          if fmt == '%Y-%m-%d' else '2026-11-30 10:00'):
            self.run_train()
            first = [p.read_text() for p in digests]
            self.now += 3600
            self.run_train()
        for before, path in zip(first, digests):
            self.assertIn('waiting: promotion interval limit', before)
            text = path.read_text()
            self.assertEqual(text.count(release_train.DIGEST_HEADING), 1)
            self.assertTrue(text.startswith('# Autopilot digest\n'))
            self.assertIn('## Needs you\n- nothing\n', text)
            for line in ('built bbbbbbbbbbbb', 'gate passed bbbbbbbbbbbb', 'canary started bbbbbbbbbbbb',
                         'promoted bbbbbbbbbbbb (from aaaaaaaaaaaa)'):
                self.assertIn(line, text)
            self.assertNotIn('- Waiting:', text)

    def test_disabled_train_does_nothing(self):
        release_train.config_path().write_text(json.dumps({'enabled': False, 'configs': self.configs}))
        self.assertEqual(self.run_train(), 'disabled')
        self.assertEqual(self.rel.calls, [])


if __name__ == '__main__':
    unittest.main()
