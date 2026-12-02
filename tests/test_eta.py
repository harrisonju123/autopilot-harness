import importlib.util
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location('autopilot_eta', Path(__file__).resolve().parents[1] / 'harness/eta.py')
eta = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eta)


def task(tid, provider='codex', dependencies=(), state='queued', ui=False, **fields):
    return {'id': tid, 'title': tid, 'provider': provider, 'depends_on': list(dependencies),
            'owned_paths': ['apps/web/view.ts' if ui else 'engine/sim.py'], 'state': state, **fields}


class EtaTests(unittest.TestCase):
    def setUp(self):
        self.now = 10000
        self.tasks, self.jobs = [], []
        for provider, ui, durations in [('codex', False, [100, 200, 300, 400]),
                                        ('codex', True, [2000, 2200]),
                                        ('claude', True, [600, 900, 1200, 1500])]:
            for i, seconds in enumerate(durations):
                tid = '%s-%s-%d' % (provider, ui, i)
                self.tasks.append(task(tid, provider, state='done', ui=ui, updated_at=1000 + seconds))
                self.jobs.append({'task_id': tid, 'kind': 'build', 'started_at': 1000})
        self.tasks.extend([task('A'), task('B', 'claude', ['A'], ui=True),
                           task('C', dependencies=['A']), task('D', dependencies=['B', 'C'])])
        self.config = {'milestones': [{'name': 'Playable', 'tasks': ['D', 'C']}]}

    def estimate(self, **kwargs):
        return eta.estimate_milestones(self.config, self.tasks, self.jobs, self.now, **kwargs)[0]

    def test_graph_uses_provider_and_ui_cycle_percentiles_and_shared_critical_path(self):
        result = self.estimate()
        self.assertEqual(result['seconds'], [1550, 1925])
        self.assertEqual(result['eta'], [11550, 11925])
        self.assertEqual(result['critical_path'], ['A', 'B', 'D'])
        self.assertEqual([step['id'] for step in result['remaining_steps']], ['A', 'B', 'C', 'D'])
        self.assertIn({'provider': 'codex', 'category': 'non-ui', 'median': 250, 'p75': 325,
                       'samples': 4}, result['cycle_times'])
        self.assertFalse(result['complete'])

    def test_in_flight_cycles_subtract_elapsed_time_but_never_claim_unfinished_work_is_done(self):
        self.jobs.append({'task_id': 'A', 'kind': 'build', 'started_at': self.now - 100})
        self.assertEqual(self.estimate()['seconds'], [1450, 1825])
        self.jobs[-1]['started_at'] = self.now - 10000
        result = self.estimate()
        self.assertIsNone(result['eta'])
        self.assertIn('A has exhausted its measured p75 cycle time', result['reasons'])
        self.assertFalse(result['complete'])

    def test_block_missing_history_and_invalid_graph_have_no_promised_eta(self):
        for mutate, reason in [
                (lambda: self.tasks[-4].update(state='blocked', question='Choose a direction'), 'Choose a direction'),
                (lambda: self.tasks[-4].update(state='queued', provider='unknown'), 'no measured'),
                (lambda: self.tasks[-4].update(provider='codex', depends_on=['MISSING']), 'unknown task'),
                (lambda: self.tasks[-4].update(depends_on=['D']), 'dependency cycle')]:
            mutate()
            with self.subTest(reason=reason):
                result = self.estimate()
                self.assertIsNone(result['eta'])
                self.assertFalse(result['complete'])
                self.assertIn(reason, '; '.join(result['reasons']))

    def test_superseded_replacements_and_completed_dependencies(self):
        self.tasks[-4].update(state='superseded', superseded_by=['R'])
        self.tasks.append(task('R', state='done'))
        result = self.estimate()
        self.assertEqual(result['critical_path'], ['B', 'D'])
        self.assertEqual(result['seconds'], [1300, 1600])
        self.tasks[-1].update(state='blocked')
        self.assertIsNone(self.estimate()['eta'])
        for t in self.tasks:
            if t['id'] in ('C', 'D'):
                t['state'] = 'done'
        self.assertTrue(self.estimate(waiting=['dispatch paused'])['complete'])

    def test_pause_withholds_wall_clock_eta_without_changing_task_state(self):
        result = self.estimate(waiting=['dispatch paused'])
        self.assertIsNone(result['eta'])
        self.assertIn('dispatch paused', result['reasons'])
        self.assertEqual(self.tasks[-1]['state'], 'queued')

    def test_slip_compares_absolute_forecast_to_retained_baseline_with_strict_threshold(self):
        baseline = {'at': 1000, 'eta_upper': 2000}
        current = {'complete': False, 'eta': [2000, 2500]}
        self.assertFalse(eta.slipped(baseline, current))
        current['eta'][1] += 1
        self.assertTrue(eta.slipped(baseline, current))
        self.assertFalse(eta.slipped(None, current))
        self.assertFalse(eta.slipped(baseline, {'complete': True, 'eta': [3000, 3000]}))
        self.assertFalse(eta.slipped(baseline, {'complete': False, 'eta': None}))

    def test_configuration_requires_named_nonempty_task_sets(self):
        for values in ({}, [{'name': 'x', 'tasks': []}], [{'name': 'x', 'tasks': ['A']}] * 2):
            with self.subTest(values=values), self.assertRaises(ValueError):
                eta.milestones({'milestones': values})


if __name__ == '__main__':
    unittest.main()
