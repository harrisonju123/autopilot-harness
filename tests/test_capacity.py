import atexit
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1] / 'harness/capacity.py'
spec = importlib.util.spec_from_file_location('capacity_unit', MODULE)
capacity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capacity)
PROCESS_TABLE = capacity.process_table
SUITE_HOME = tempfile.TemporaryDirectory(prefix='autopilot-capacity-suite-')
SUITE_ENVIRONMENT = patch.dict(os.environ, {'AUTOPILOT_HOME': SUITE_HOME.name})
SUITE_ENVIRONMENT.start()
SUITE_LOAD = patch.object(capacity.os, 'getloadavg', return_value=(0, 0, 0))
SUITE_LOAD.start()
atexit.register(SUITE_LOAD.stop)
atexit.register(SUITE_HOME.cleanup)
atexit.register(SUITE_ENVIRONMENT.stop)


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-capacity-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        environment = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'home')})
        environment.start()
        self.addCleanup(environment.stop)
        self.table = {os.getpid(): {'start': 'supervisor', 'command': 'unit-supervisor'}}
        processes = patch.object(capacity, 'process_table', side_effect=lambda: self.table)
        processes.start()
        self.addCleanup(processes.stop)
        self.idle_sampler = patch.object(capacity, 'sample_cpu_idle', return_value=45)
        self.sample_idle = self.idle_sampler.start()
        self.addCleanup(self.idle_sampler.stop)
        self.first = capacity.Capacity(lock_timeout=0.05)
        self.second = capacity.Capacity(lock_timeout=0.05)
        self.maximum(4)

    def maximum(self, limit):
        with self.first.locked() as state:
            state['machine_max_per_provider'] = limit

    def job(self, name, pid=None, start='worker'):
        directory = self.root / name
        directory.mkdir()
        if pid:
            (directory / 'started.json').write_text(json.dumps({'pid': pid, 'start': start}))
        return directory

    def test_high_load_with_high_idle_admits_until_hard_ceiling_and_observes_override(self):
        with patch.object(capacity.os, 'getloadavg', return_value=(26, 15, 10)) as load, patch.object(capacity.os, 'cpu_count', return_value=14):
            view = self.first.admission()
            self.assertEqual(view['load_limit'], 56)
            self.assertEqual(view['idle_pct'], 45)
            self.assertFalse(view['deferred'])
            load.return_value = (65, 40, 30)
            self.assertEqual(self.first.admission()['rule'], 'load')
            self.assertFalse(self.first.admission(essential=True)['deferred'])
            with self.first.locked() as state:
                state['load_limit'] = 70
            self.assertFalse(self.second.admission()['deferred'])
        for limit in (0, -1, True, '21', float('inf')):
            with self.subTest(limit=limit), self.assertRaises(capacity.CapacityError):
                state = json.loads(self.first.path.read_text())
                state['load_limit'] = limit
                self.first.validate(state)

    def test_low_idle_requires_two_distinct_samples_and_recovers(self):
        self.sample_idle.side_effect = [10, 12, 30, 10]
        with patch.object(capacity.time, 'time', return_value=100) as clock:
            self.assertFalse(self.first.admission()['deferred'])
            clock.return_value = 129.9
            self.assertFalse(self.second.admission()['deferred'])
            self.assertEqual(self.sample_idle.call_count, 1)
            clock.return_value = 130
            view = self.second.admission()
            self.assertEqual(view['rule'], 'idle')
            self.assertIn('idle 12.0%', view['reason'])
            self.assertIn('load 0.00; rule idle', view['reason'])
            self.assertFalse(self.first.admission(essential=True)['deferred'])
            restarted = capacity.Capacity(home=self.first.home)
            self.assertEqual(restarted.admission()['rule'], 'idle')
            self.assertEqual(self.sample_idle.call_count, 2)
            clock.return_value = 160
            self.assertFalse(restarted.admission()['deferred'])
            clock.return_value = 190
            self.assertFalse(restarted.admission()['deferred'])

    def test_idle_policy_is_validated_and_reapplied_to_cached_samples(self):
        self.sample_idle.return_value = 20
        with patch.object(capacity.time, 'time', return_value=100) as clock:
            self.first.admission()
            clock.return_value = 130
            self.first.admission()
            with self.first.locked() as state:
                state['min_idle_pct'] = 25
            self.assertEqual(self.second.admission()['rule'], 'idle')
            with self.first.locked() as state:
                state['min_idle_pct'] = 20
            self.assertFalse(self.second.admission()['deferred'])
        for minimum in (-1, 101, True, '15', float('inf'), float('nan')):
            with self.subTest(minimum=minimum), self.assertRaises(capacity.CapacityError):
                state = json.loads(self.first.path.read_text())
                state['min_idle_pct'] = minimum
                self.first.validate(state)

    def test_sampling_failure_uses_load_ceiling_and_breaks_low_idle_sequence(self):
        self.sample_idle.side_effect = [5, capacity.CapacityError('top unavailable'), 5, 5]
        with patch.object(capacity.time, 'time', return_value=100) as clock, \
                patch.object(capacity.os, 'cpu_count', return_value=14), \
                patch.object(capacity.os, 'getloadavg', return_value=(26, 0, 0)) as load:
            self.first.admission()
            clock.return_value = 130
            view = self.first.admission()
            self.assertFalse(view['deferred'])
            self.assertIsNone(view['idle_pct'])
            self.assertEqual(view['idle_error'], 'top unavailable')
            load.return_value = (65, 0, 0)
            self.assertEqual(self.second.admission()['rule'], 'load')
            self.assertEqual(self.sample_idle.call_count, 2)
            load.return_value = (26, 0, 0)
            clock.return_value = 160
            self.assertFalse(self.second.admission()['deferred'])
            clock.return_value = 190
            self.assertEqual(self.second.admission()['rule'], 'idle')

    def test_read_only_admission_uses_saved_sample_without_sampling_or_writing(self):
        self.first.admission()
        before = self.first.path.read_bytes()
        with patch.object(capacity.time, 'time', return_value=10 ** 12), \
                patch.object(self.second, 'locked', side_effect=AssertionError('status locked')), \
                patch.object(capacity, 'sample_cpu_idle', side_effect=AssertionError('status sampled')):
            self.assertEqual(self.second.admission(read_only=True)['idle_pct'], 45)
            missing = capacity.Capacity(home=self.root / 'missing')
            self.assertIsNone(missing.admission(read_only=True)['idle_pct'])
            self.assertFalse(missing.home.exists())
        self.assertEqual(self.first.path.read_bytes(), before)

    def test_invalid_saved_idle_evidence_fails_closed_without_sampling_or_replacing_state(self):
        self.first.admission()
        before = json.loads(self.first.path.read_text())
        for sample in (None, {}, dict(before['cpu_idle'], idle_pct=True),
                       dict(before['cpu_idle'], sampled_at=float('inf')),
                       dict(before['cpu_idle'], idle_pct=None, error=None)):
            state = dict(before, cpu_idle=sample)
            self.first.path.write_text(json.dumps(state))
            invalid = self.first.path.read_bytes()
            with self.subTest(sample=sample), self.assertRaises(capacity.CapacityError):
                self.second.admission()
            self.assertEqual(self.first.path.read_bytes(), invalid)
        self.assertEqual(self.sample_idle.call_count, 1)

    def test_top_sampling_uses_measured_interval_and_handles_failures(self):
        self.idle_sampler.stop()
        measured = 'CPU usage: 10.0% user, 5.0% sys, 85.0% idle\nCPU usage: 40.0% user, 15.0% sys, 45.0% idle\n'
        with patch.object(capacity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, measured, '')) as run:
            self.assertEqual(capacity.sample_cpu_idle(), 45)
            self.assertEqual(run.call_args.args[0], ['top', '-l', '2', '-n', '0', '-s', '1'])
            self.assertEqual(run.call_args.kwargs['env']['LC_ALL'], 'C')
        for result in (subprocess.CompletedProcess([], 1, measured, 'denied'),
                       subprocess.CompletedProcess([], 0, measured.splitlines()[0], ''),
                       subprocess.CompletedProcess([], 0, measured.replace('45.0%', '145.0%'), '')):
            with self.subTest(result=result), patch.object(capacity.subprocess, 'run', return_value=result), \
                    self.assertRaises(capacity.CapacityError):
                capacity.sample_cpu_idle()
        for error in (OSError('unavailable'), subprocess.TimeoutExpired('top', 5)):
            with self.subTest(error=error), patch.object(capacity.subprocess, 'run', side_effect=error), \
                    self.assertRaises(capacity.CapacityError):
                capacity.sample_cpu_idle()

    def supervisors(self):
        self.first = capacity.Capacity(supervisor=self.root / 'product', project='game-project')
        self.second = capacity.Capacity(supervisor=self.root / 'harness', project='autopilot')
        self.first.publish({'codex': True, 'claude': True})
        self.second.publish({'codex': True, 'claude': True})

    def test_product_reservation_keeps_half_the_slots_with_both_supervisors_ready(self):
        self.supervisors()
        for index in range(2):
            self.assertTrue(self.second.reserve('codex', self.job('harness-%d' % index)))
        self.assertFalse(self.second.reserve('codex', self.job('deferred')))
        view = self.second.snapshot('codex')
        self.assertEqual((view['supervisor_share'], view['supervisor_active_jobs']), (2, 2))
        self.assertIn('game-project', view['reservation_reason'])
        self.assertEqual(next(s for s in view['supervisors'] if s['project'] == 'autopilot')['deferrals'], 1)
        for index in range(2):
            self.assertTrue(self.first.reserve('codex', self.job('product-%d' % index)))
        self.assertFalse(self.first.reserve('codex', self.job('full')))
        self.assertEqual(self.first.snapshot('codex')['machine_active_jobs'], 4)

    def test_idle_reservation_is_lent_and_returning_demand_never_preempts_live_jobs(self):
        self.supervisors()
        self.first.publish({'codex': False})
        directories = [self.job('borrowed-%d' % index, 100 + index) for index in range(4)]
        for index, directory in enumerate(directories):
            self.table[100 + index] = {'start': 'worker', 'command': 'worker'}
            self.assertTrue(self.second.reserve('codex', directory))
        self.first.publish({'codex': True})
        before = json.loads(self.first.path.read_text())['jobs']
        self.assertFalse(self.first.reserve('codex', self.job('product-waits')))
        self.assertEqual(json.loads(self.first.path.read_text())['jobs'], before)
        self.second.release(directories[0])
        self.assertFalse(self.second.reserve('codex', self.job('harness-waits')))
        self.assertTrue(self.first.reserve('codex', self.job('product-starts')))
        self.assertEqual(self.second.snapshot('codex')['supervisor_active_jobs'], 3)

    def test_policy_overrides_per_provider_and_odd_default_survive_restart(self):
        self.maximum({'codex': 5, 'claude': 2})
        self.supervisors()
        self.assertEqual(self.first.snapshot('codex')['reserved_min'], 3)
        with self.first.locked() as state:
            policy = state['supervisors'][self.first.supervisor]
            policy.update(priority=250, reserved_min_per_provider={'codex': 4, 'claude': 0})
        restarted = capacity.Capacity(supervisor=self.first.supervisor, project='game-project')
        restarted.publish({'codex': True, 'claude': False})
        self.assertTrue(self.second.reserve('codex', self.job('one-harness')))
        self.assertFalse(self.second.reserve('codex', self.job('reserved')))
        self.assertTrue(self.second.reserve('claude', self.job('claude-one')))
        self.assertTrue(self.second.reserve('claude', self.job('claude-two')))
        shares = self.second.snapshot('codex')['supervisors']
        self.assertEqual((shares[0]['priority'], shares[0]['reserved_min']), (250, 4))

    def test_capacity_probe_registers_auxiliary_supervisor_and_claim_rechecks_demand(self):
        self.first = capacity.Capacity(supervisor=self.root / 'product', project='game-project')
        self.second = capacity.Capacity(supervisor=self.root / 'ops-gates', project='autopilot')
        self.first.publish({'codex': False})
        self.assertEqual(self.second.snapshot('codex')['supervisor_share'], 4)
        for index in range(3):
            self.assertTrue(self.second.reserve('codex', self.job('auxiliary-%d' % index)))
        self.assertIsNone(self.second.snapshot('codex')['reservation_reason'])
        self.first.publish({'codex': True})
        self.assertIn('game-project', self.second.snapshot('codex')['reservation_reason'])
        self.assertFalse(self.second.reserve('codex', self.job('raced-claim')))
        self.assertTrue(self.first.reserve('codex', self.job('product-claim')))
        self.assertEqual(self.second.snapshot('codex')['supervisor_active_jobs'], 3)

    def test_dead_supervisor_lends_reservation_but_retains_surviving_worker(self):
        self.supervisors()
        directory = self.job('product-worker', 101)
        self.table[101] = {'start': 'worker', 'command': 'worker'}
        self.assertTrue(self.first.reserve('codex', directory))
        with self.first.locked() as state:
            state['supervisors'][self.first.supervisor]['owner'] = {'pid': 999, 'start': 'dead'}
        for index in range(3):
            self.assertTrue(self.second.reserve('codex', self.job('lent-%d' % index)))
        view = self.second.snapshot('codex')
        self.assertEqual(view['machine_active_jobs'], 4)
        self.assertFalse(next(s for s in view['supervisors'] if s['project'] == 'game-project')['ready'])
        self.assertIn(str(directory.resolve()), json.loads(self.first.path.read_text())['jobs'])

    def test_invalid_supervisor_policy_fails_closed_without_replacing_state(self):
        self.supervisors()
        before = self.first.path.read_bytes()
        for field, value in [('priority', True), ('reserved_min_per_provider', -1),
                             ('reserved_min_per_provider', {'codex': 'half'}), ('ready', {'codex': 1})]:
            state = json.loads(before)
            state['supervisors'][self.first.supervisor][field] = value
            self.first.path.write_text(json.dumps(state))
            invalid = self.first.path.read_bytes()
            with self.subTest(field=field, value=value), self.assertRaises(capacity.CapacityError):
                self.second.reserve('codex', self.root / 'invalid')
            self.assertEqual(self.first.path.read_bytes(), invalid)
        self.first.path.write_bytes(before)

    def test_gate_marker_defers_other_supervisors_and_stale_marker_does_not(self):
        with patch.object(capacity.os, 'getloadavg', return_value=(0, 0, 0)):
            with self.first.gate_in_progress(os.getpid()):
                view = self.second.admission()
                self.assertTrue(view['deferred'])
                self.assertEqual(view['gate']['pid'], os.getpid())
                self.assertFalse(self.second.admission(essential=True)['deferred'])
            self.assertFalse(self.second.admission()['deferred'])
            marker = self.first.home / 'gate-in-progress.json'
            marker.write_text(json.dumps({'pid': os.getpid()}))
            self.assertFalse(self.second.admission()['deferred'])
            self.assertTrue(marker.exists())

    def test_shared_slots_dead_identities_and_pid_reuse(self):
        self.maximum({'codex': 1, 'claude': 2})
        directory = self.job('first', 101)
        self.table[101] = {'start': 'worker', 'command': 'worker'}
        self.assertTrue(self.first.reserve('codex', directory))
        self.assertFalse(self.second.reserve('codex', self.job('blocked')))
        self.assertTrue(self.second.reserve('claude', self.job('independent')))
        self.table[101]['start'] = 'different-process'
        self.assertTrue(self.second.reserve('codex', self.job('replacement')))
        state = json.loads(self.first.path.read_text())
        self.assertNotIn(str(directory), state['jobs'])
        self.assertEqual(self.first.snapshot('codex')['machine_active_jobs'], 1)

    def test_surviving_provider_retains_slot_after_wrapper_and_supervisor_exit(self):
        self.maximum(1)
        directory = self.job('first', 101)
        (directory / 'provider.json').write_text(json.dumps({'pid': 102, 'start': 'provider'}))
        self.table[102] = {'start': 'provider', 'command': 'provider'}
        self.assertTrue(self.first.reserve('codex', directory))
        self.table.pop(os.getpid())
        self.assertFalse(self.second.reserve('codex', self.job('blocked')))
        self.assertEqual(capacity.Capacity().snapshot('codex')['machine_active_jobs'], 1)
        self.table.pop(102)
        self.assertEqual(self.second.snapshot('codex')['machine_active_jobs'], 0)

    def test_restart_imports_existing_jobs_before_reserving_and_excludes_checks(self):
        self.maximum(1)
        directory = self.job('legacy')
        self.table[101] = {'start': 'worker', 'command': 'provider'}
        jobs = [{'job_dir': str(directory), 'provider': 'codex', 'state': 'running',
                 'pid': 101, 'proc_start': 'worker'},
                {'job_dir': str(self.root / 'checking'), 'provider': 'claude', 'state': 'completing',
                 'pid': 102, 'proc_start': 'checks'}]
        self.assertEqual(self.first.snapshot('codex', jobs)['machine_active_jobs'], 1)
        self.assertFalse(self.second.reserve('codex', self.job('blocked')))
        self.assertEqual(self.second.snapshot('claude')['machine_active_jobs'], 0)

    def test_dead_reservation_owner_is_reclaimed_and_unreadable_identity_is_retained(self):
        self.maximum(1)
        first = self.job('reservation')
        self.assertTrue(self.first.reserve('codex', first))
        self.table[os.getpid()]['start'] = 'replacement-supervisor'
        self.assertEqual(self.second.snapshot('codex')['machine_active_jobs'], 0)
        self.assertTrue(self.second.reserve('codex', first))
        (first / 'started.json').write_text('{')
        self.table.clear()
        self.assertEqual(self.second.snapshot('codex')['machine_active_jobs'], 1)

    def test_new_wrapper_identity_cannot_be_reclaimed_using_an_older_process_snapshot(self):
        self.maximum(1)
        directory = self.job('launching')
        self.assertTrue(self.first.reserve('codex', directory))
        def launch_after_snapshot():
            (directory / 'started.json').write_text(json.dumps({'pid': 101, 'start': 'new-wrapper'}))
            return self.table
        with patch.object(capacity, 'process_table', side_effect=launch_after_snapshot):
            self.assertEqual(self.second.snapshot('codex')['machine_active_jobs'], 1)
        self.table[101] = {'start': 'new-wrapper', 'command': 'wrapper'}
        self.assertFalse(self.second.reserve('codex', self.job('blocked')))

    def test_shared_halving_backoff_recovery_and_idempotent_feedback(self):
        clock = patch.object(capacity.time, 'time', return_value=100)
        fake_time = clock.start()
        self.addCleanup(clock.stop)
        directories = [self.job(str(index), 100 + index) for index in range(4)]
        for index, directory in enumerate(directories):
            self.table[100 + index] = {'start': 'worker', 'command': 'worker'}
            self.assertTrue(self.first.reserve('codex', directory))
        self.second.feedback('codex', directories[0], 'rate_limit', 60)
        self.second.feedback('codex', directories[0], 'rate_limit', 60)
        view = self.first.snapshot('codex')
        self.assertEqual((view['effective_limit'], view['machine_active_jobs'], view['backoff_until']), (2, 4, 160))
        self.assertEqual(view['capacity_reason'], 'rate limit backoff')
        self.assertFalse(self.first.reserve('codex', self.job('fifth')))
        self.first.feedback('codex', directories[1], 'ok', 60)
        self.assertEqual(self.second.snapshot('codex')['effective_limit'], 2)
        fake_time.return_value = 161
        self.first.feedback('codex', directories[2], 'ok', 60)
        self.first.feedback('codex', directories[2], 'ok', 60)
        self.assertEqual(self.second.snapshot('codex')['effective_limit'], 3)
        self.second.feedback('codex', directories[3], 'ok', 60)
        self.assertEqual(self.first.snapshot('codex')['effective_limit'], 4)
        self.assertEqual(self.first.snapshot('codex')['capacity_reason'], 'machine maximum')
        self.first.feedback('codex', self.job('again'), 'rate_limit', 60)
        fake_time.return_value = 170
        self.second.feedback('codex', self.job('again-again'), 'rate_limit', 60)
        self.assertEqual(self.first.snapshot('codex')['effective_limit'], 2)
        self.assertEqual(self.second.snapshot('codex')['backoff_until'], 221)
        fake_time.return_value = 222
        self.second.feedback('codex', self.job('next-backoff'), 'rate_limit', 60)
        self.assertEqual(self.first.snapshot('codex')['effective_limit'], 1)
        self.assertEqual(self.first.snapshot('claude')['effective_limit'], 4)

    def test_unlimited_capacity_learns_a_finite_limit_and_recovers_one_slot(self):
        self.maximum(0)
        self.assertEqual(self.first.snapshot('codex')['effective_limit'], 0)
        with patch.object(capacity.time, 'time', return_value=100):
            self.first.feedback('codex', self.job('limited'), 'rate_limit', 60, local_limit=8)
        self.assertEqual(self.second.snapshot('codex')['effective_limit'], 4)
        self.second.feedback('codex', self.job('healthy'), 'ok', 60)
        self.assertEqual(self.first.snapshot('codex')['effective_limit'], 5)

    def test_uncapped_recovery_finishes_and_the_next_rate_limit_reduces_dispatch(self):
        self.maximum(0)
        for index in range(4):
            self.table[100 + index] = {'start': 'worker', 'command': 'worker'}
            self.assertTrue(self.first.reserve('codex', self.job('active-%d' % index, 100 + index)))
        with patch.object(capacity.time, 'time', return_value=100):
            self.first.feedback('codex', self.job('limited'), 'rate_limit', 60)
        self.assertEqual(self.second.snapshot('codex')['effective_limit'], 2)
        restarted = capacity.Capacity()
        with patch.object(capacity.time, 'time', return_value=161):
            restarted.feedback('codex', self.job('recovery-1'), 'ok', 60)
            self.assertEqual(self.first.snapshot('codex')['effective_limit'], 3)
            for index in range(100):
                self.second.feedback('codex', self.job('healthy-%d' % index), 'ok', 60)
            recovered = restarted.snapshot('codex')
            self.assertEqual(recovered['effective_limit'], 0)
            self.assertEqual(recovered['capacity_reason'], 'unlimited')
            self.assertNotIn('recovery_limit', json.loads(self.first.path.read_text())['providers']['codex'])
            restarted.feedback('codex', self.job('limited-again'), 'rate_limit', 60)
            view = self.first.snapshot('codex')
            self.assertEqual((view['effective_limit'], view['machine_active_jobs']), (2, 4))
            self.assertEqual(view['capacity_reason'], 'rate limit backoff')
            self.assertFalse(self.second.reserve('codex', self.job('blocked-again')))

    def test_legacy_uncapped_state_recovers_without_preserving_an_inflated_limit(self):
        self.maximum(0)
        with self.first.locked() as state:
            state['providers']['codex'] = {'effective_limit': 102, 'high_water': 4, 'backoff_until': 0}
        with patch.object(capacity.time, 'time', return_value=100):
            self.second.feedback('codex', self.job('limited'), 'rate_limit', 60)
        self.assertEqual(self.first.snapshot('codex')['effective_limit'], 2)
        with patch.object(capacity.time, 'time', return_value=161):
            self.first.feedback('codex', self.job('healthy-1'), 'ok', 60)
            self.second.feedback('codex', self.job('healthy-2'), 'ok', 60)
        self.assertEqual(self.first.snapshot('codex')['capacity_reason'], 'unlimited')

    def test_read_only_snapshot_neither_locks_reclaims_nor_creates_state(self):
        directory = self.job('first', 101)
        self.table[101] = {'start': 'worker', 'command': 'worker'}
        self.assertTrue(self.first.reserve('codex', directory))
        self.table.pop(101)
        before = self.first.path.read_bytes()
        with self.first.locked(), patch.object(capacity, 'process_table', side_effect=AssertionError('read ran ps')):
            self.assertEqual(self.second.snapshot('codex', read_only=True)['machine_active_jobs'], 1)
        self.assertEqual(self.first.path.read_bytes(), before)
        self.assertEqual(self.second.snapshot('codex')['machine_active_jobs'], 0)
        missing = capacity.Capacity(home=self.root / 'absent-home')
        self.assertEqual(missing.snapshot('codex', read_only=True)['capacity_reason'], 'unlimited')
        self.assertFalse(missing.home.exists())

    def test_lock_contention_in_another_process_fails_closed_and_preserves_file(self):
        code = '\n'.join([
            'import importlib.util, sys',
            'spec = importlib.util.spec_from_file_location("capacity", sys.argv[1])',
            'module = importlib.util.module_from_spec(spec)',
            'spec.loader.exec_module(module)',
            'try:',
            '    module.Capacity(lock_timeout=0.05).reserve("codex", sys.argv[2])',
            'except module.CapacityError as error:',
            '    print(error)',
            '    raise SystemExit(23)',
        ])
        before = self.first.path.read_bytes()
        with self.first.locked():
            result = subprocess.run([sys.executable, '-I', '-c', code, str(MODULE), str(self.root / 'contender')],
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertIn('lock busy', result.stdout)
        self.assertEqual(self.first.path.read_bytes(), before)
        self.assertTrue(self.second.reserve('codex', self.job('after-lock')))

    def test_corrupt_file_or_process_inspection_never_releases_slots(self):
        directory = self.job('first')
        self.assertTrue(self.first.reserve('codex', directory))
        before = self.first.path.read_bytes()
        with patch.object(capacity, 'process_table', side_effect=capacity.CapacityError('ps failed')):
            with self.assertRaises(capacity.CapacityError):
                self.second.reserve('codex', self.job('blocked'))
        self.assertEqual(self.first.path.read_bytes(), before)
        for data in ('{', '{}', '{"version":2}', json.dumps(dict(json.loads(before), machine_max_per_provider=-1))):
            self.first.path.write_text(data)
            with self.assertRaises(capacity.CapacityError):
                self.second.snapshot('codex')
            self.assertEqual(self.first.path.read_text(), data)

    def test_process_inspection_requires_successful_complete_identities(self):
        with patch.object(capacity.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 0,
                '123 S Mon Nov 30 12:00:00 2026 provider --job-dir /tmp/job\n124 Z Mon Nov 30 12:00:00 2026 zombie\n', '')
            self.assertEqual(PROCESS_TABLE(), {123: {
                'start': 'Mon Nov 30 12:00:00 2026', 'command': 'provider --job-dir /tmp/job'}})
            for code, output in ((1, ''), (0, '123 S invalid')):
                run.return_value = subprocess.CompletedProcess([], code, output, '')
                with self.assertRaises(capacity.CapacityError):
                    PROCESS_TABLE()
