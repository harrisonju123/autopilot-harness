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


class SchedulingTests(SupervisorCase):
    def test_tmp_alert_filters_age_owner_and_symlinks_and_fires_once_per_episode(self):
        self.assertEqual(self.sup.cfg.tmp_alert_gb, 1)
        self.sup.cfg.tmp_alert_gb = 0.0000001
        root = runner.TMP_ALERT_ROOT
        for name, size, age in (('old-clone', 200, 7201), ('largest', 300, 8000), ('fresh', 1000, 100)):
            directory = root / name
            directory.mkdir()
            (directory / 'blob').write_bytes(b'x' * size)
            os.utime(directory, (runner.now() - age,) * 2)
        (root / 'linked').symlink_to(root / 'fresh', target_is_directory=True)
        (root / 'old-clone' / 'linked').symlink_to(root / 'fresh', target_is_directory=True)
        (root / 'loose-file').write_bytes(b'x' * 1000)
        foreign = root / 'foreign'
        foreign.mkdir()
        (foreign / 'blob').write_bytes(b'x' * 1000)
        os.utime(foreign, (runner.now() - 8000,) * 2)
        original = Path.lstat
        def info(path):
            result = original(path)
            if path == foreign:
                values = list(result)
                values[4] = os.getuid() + 1
                return os.stat_result(values)
            return result
        os.utime(root / 'old-clone', (runner.now() - 8000,) * 2)
        with patch.object(Path, 'lstat', info), patch.object(self.sup, 'maybe_digest'):
            self.sup.health_tick()
            message = self.sup.health_alerts()['tmp']
            self.assertIn('500 bytes', message)
            self.assertIn('largest: largest: 300 bytes, old-clone: 200 bytes', message)
            for name in ('fresh:', 'linked:', 'foreign:', 'loose-file:'):
                self.assertNotIn(name, message)
            self.sup.close()
            self.sup = runner.Supervisor(self.config).open_db()
            self.sup.cfg.tmp_alert_gb = 0.0000001
            with patch.object(self.sup, 'maybe_digest'):
                self.sup.health_tick()
                events = lambda: self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'HEALTH: %holds%user-owned directories%'").fetchone()[0]
                self.assertEqual(events(), 1)
                self.sup._health_next = 0
                with patch.object(runner, 'stale_tmp_directories', side_effect=PermissionError('size denied')):
                    self.sup.health_tick()
                self.assertIn('tmp_size', self.sup.health_alerts())
                self.assertIn('tmp', self.sup.health_alerts())
                self.assertEqual(events(), 1)
                for name in ('old-clone', 'largest'):
                    (root / name / 'blob').unlink()
                self.sup._health_next = 0
                self.sup.health_tick()
                self.assertNotIn('tmp', self.sup.health_alerts())
                (root / 'largest' / 'blob').write_bytes(b'x' * 200)
                os.utime(root / 'largest', (runner.now() - 8000,) * 2)
                self.sup._health_next = 0
                self.sup.health_tick()
                self.assertEqual(events(), 2)

    def test_tmp_alert_config_rejects_invalid_thresholds(self):
        raw = json.loads(self.config.read_text())
        for value in (-1, True, '1', None, float('inf'), float('nan')):
            with self.subTest(value=value):
                self.config.write_text(json.dumps(dict(raw, tmp_alert_gb=value)))
                with self.assertRaises(runner.SupervisorError):
                    runner.Config(self.config)

    def test_deferred_load_and_count_reach_digest_and_dashboard_tile(self):
        dashboard = runner.load_sibling('dashboard')
        with patch.object(runner.capacity.os, 'getloadavg', return_value=(65, 0, 0)), patch.object(runner.capacity.os, 'cpu_count', return_value=14):
            self.sup.machine_admission(record=True)
            self.sup.write_digest()
            admission = self.sup.status_data()['machine_admission']
            self.assertEqual(admission['deferral_episodes_24h'], 1)
        path = next((self.sup.state_dir / 'digests').glob('digest-*.md'))
        self.assertIn('machine load 65.00; limit 56.00; 14 CPUs', path.read_text())
        snapshot = dashboard.project_snapshot(self.config)
        label, count = next((label, count) for label, count in snapshot['digest']['numbers'] if label.startswith('machine deferrals'))
        self.assertEqual(count, 1)
        self.assertIn('machine load 65.00 / limit 56.00', label)
        self.assertIn('machine load 65.00 / limit 56.00', dashboard.render_project(snapshot))

    def test_paused_held_and_cooling_work_does_not_hold_a_reservation(self):
        self.assertTrue(self.sup.publish_capacity_ready())
        self.assertTrue(json.loads(self.sup.capacity.path.read_text())['supervisors'][str(self.sup.state_dir)]['ready']['codex'])
        for change in ('pause', 'hold', 'cooldown'):
            with self.subTest(change=change):
                if change == 'pause':
                    self.sup.set_setting('paused', '1')
                elif change == 'hold':
                    self.sup.upd('T1', hold_reason='inspect')
                else:
                    self.sup.db.execute('UPDATE providers SET cooldown_until=?', (runner.now() + 300,))
                self.sup.publish_capacity_ready()
                self.assertFalse(any(json.loads(self.sup.capacity.path.read_text())['supervisors'][str(self.sup.state_dir)]['ready'].values()))
                self.sup.set_setting('paused', '0')
                self.sup.upd('T1', hold_reason=None)

    def test_private_data_config_rejects_unsafe_locations_mounts_and_prefixes(self):
        self.private_repo()
        raw = json.loads(self.config.read_text())
        configured = raw['private_data']
        invalid = [('path', 'relative'), ('path', str(self.sup.cfg.repo / 'data')),
                   ('path', str(self.sup.cfg.worktree_root / 'data')), ('path', str(self.root)),
                   ('mount', '/absolute'), ('mount', '../escape'), ('mount', 'local/../escape'),
                   ('mount', '.git/private'), ('mount', 'local/'), ('mount', ''),
                   ('writable_for', 'DATA-'), ('writable_for', ['']), ('writable_for', [1]),
                   ('mount_for', 'F047'), ('mount_for', ['']), ('mount_for', None)]
        invalid += [('budget_gb', value) for value in (0, -1, True, '5', None, float('inf'), float('nan'))]
        for key, value in invalid:
            with self.subTest(key=key, value=value):
                raw['private_data'] = dict(configured, **{key: value})
                self.config.write_text(json.dumps(raw))
                with self.assertRaises(runner.SupervisorError):
                    runner.Config(self.config)

    def test_private_data_budget_alert_is_once_per_episode_and_survives_restart(self):
        self.private_repo()
        self.assertEqual(self.sup.cfg.private_data.get('budget_gb', 5), 5)
        raw = json.loads(self.config.read_text())
        raw['private_data']['budget_gb'] = 0.0000001
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        packs = self.private / 'packs'
        packs.mkdir()
        pack = packs / 'final.pack'
        pack.write_bytes(b'x' * 200)
        outside = self.root / 'external'
        outside.mkdir()
        (outside / 'large').write_bytes(b'x' * 1000)
        (self.private / 'external-link').symlink_to(outside, target_is_directory=True)
        with patch.object(self.sup, 'maybe_digest'):
            self.sup.health_tick()
            message = self.sup.health_alerts()['private_data_budget']
            self.assertIn('packs: 200 bytes', message)
            self.assertNotIn('external-link:', message)
            self.sup.close()
            self.sup = runner.Supervisor(self.config).open_db()
            pack.write_bytes(b'x' * 300)
            with patch.object(self.sup, 'maybe_digest'):
                self.sup.health_tick()
                events = lambda: self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'HEALTH: private_data uses%'").fetchone()[0]
                self.assertEqual(events(), 1)
                self.assertIn('packs: 300 bytes', self.sup.health_alerts()['private_data_budget'])
                self.sup._health_next = 0
                with patch.object(runner, 'private_data_size', side_effect=PermissionError('size denied')):
                    self.sup.health_tick()
                self.assertIn('private_data_size', self.sup.health_alerts())
                self.assertIn('private_data_budget', self.sup.health_alerts())
                self.assertEqual(events(), 1)
                pack.unlink()
                self.sup._health_next = 0
                self.sup.health_tick()
                self.assertNotIn('private_data_budget', self.sup.health_alerts())
                pack.write_bytes(b'x' * 200)
                self.sup._health_next = 0
                self.sup.health_tick()
                self.assertEqual(events(), 2)
        self.assertEqual((self.private / 'save.json').read_text(), '{"season": 4}')

    def test_worker_secret_config_keeps_billing_and_runtime_environment_blocked(self):
        secret, value = self.configure_worker_secrets()
        raw = json.loads(self.config.read_text())
        entry = raw['worker_secrets']['SERVICE_API_KEY']
        for name in ('OPENAI_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CODEX_API_KEY', 'GOOGLE_API_KEY', 'PATH', 'BASH_ENV', 'ZDOTDIR',
                     'TMPDIR', 'TMP', 'TEMP', 'npm_config_cache'):
            raw['worker_secrets'] = {name: entry}
            self.config.write_text(json.dumps(raw))
            with self.subTest(name=name), self.assertRaises(runner.SupervisorError):
                runner.Config(self.config)
        for change in ({'file': 'relative'}, {'for': '*'}, {'for': ['']}, {'jobs': ['checks']}, {'jobs': 'review'}):
            raw['worker_secrets'] = {'SERVICE_API_KEY': dict(entry, **change)}
            self.config.write_text(json.dumps(raw))
            with self.subTest(change=change), self.assertRaises(runner.SupervisorError):
                runner.Config(self.config)

    def test_worker_secret_check_output_is_redacted_without_injection(self):
        secret, value = self.configure_worker_secrets()
        cd = self.root / 'secret-check'
        cd.mkdir()
        script = 'import os, sys; print(os.environ.get("SERVICE_API_KEY", "withheld")); print(open(sys.argv[1]).read())'
        meta = {'cwd': str(self.work), 'commands': [[sys.executable, '-c', script, str(secret)]], 'timeout': 30,
                'worker_secrets': self.sup.cfg.worker_secrets, 'secret_roots': self.sup.cfg.secret_roots}
        runner.write_json(cd / 'meta.json', meta)
        def launch(directory, index, cwd, out):
            return subprocess.Popen(meta['commands'][index], cwd=cwd, stdout=out, stderr=out, env=runner.child_env()), 'fixture'
        with patch.object(runner, 'proc_start', return_value='fixture'), \
                patch.object(runner, 'lstart_seconds', return_value=1), \
                patch.object(runner, 'start_check_command', side_effect=launch), \
                patch.object(runner, 'group_alive', return_value=False):
            self.assertEqual(runner.cmd_check(str(cd)), 0)
        for filename in ('command-0.out', 'checks.log', 'result.json'):
            text = (cd / filename).read_text()
            self.assertNotIn(value, text)
            self.assertIn('[REDACTED]', text)
            self.assertIn('withheld', text)

    def test_tell_hands_the_direction_to_intake_once(self):
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(['--config', str(self.config), 'tell', '-', 'Make the labs playable']), 0)
        self.assertIn('already recorded as D1', output.getvalue())
        rows = self.sup.db.execute('SELECT source, text, state FROM directions').fetchall()
        self.assertEqual([tuple(r) for r in rows], [('tell', '- Make the labs playable', 'received')])

    def test_integration_delay_rejects_invalid_config_values(self):
        config = json.loads(self.config.read_text())
        self.assertEqual(runner.Config(self.config).integration_hold, 0)
        for delay in (-1, True, '60', float('nan'), float('inf')):
            with self.subTest(delay=delay):
                config['integration_hold_seconds'] = delay
                self.config.write_text(json.dumps(config))
                with self.assertRaises(runner.SupervisorError):
                    runner.Config(self.config)

    def test_failure_normalization_ignores_runtime_identifiers(self):
        details = [
            'check src/first.py at /tmp/a123456/log on "C:\\jobs\\first file" '
            'sha a123456 at 2026-11-30T12:34:56.123Z T1-build-123 job 12345678 rc 1',
            'check lib/second.py at /var/tmp/two/log on "C:\\work\\other file" '
            'sha b987654 at 2026-12-01T01:02:03+00:00 T2-review-456 job 42 rc 127',
        ]
        self.assertEqual(runner.normalize_failure_detail(details[0]), runner.normalize_failure_detail(details[1]))
        for noise in ('first', 'a123456', '2026', '12345678', 'T1-build'):
            self.assertNotIn(noise, runner.normalize_failure_detail(details[0]))

    def test_status_lists_only_ready_tasks_waiting_for_capacity(self):
        self.job(state='running')
        self.sup.upd('T2', depends_on=[])
        with patch.object(self.sup, 'provider_has_capacity', return_value=False):
            status = self.sup.status_data()
            self.assertEqual(status['capacity_waits'], [{'task': 'T2', 'providers': ['codex', 'claude'],
                                                       'reason': 'session capacity reached for codex, claude'}])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.sup.print_status()
            self.assertIn('ready T2 waiting only for capacity', output.getvalue())
            self.sup.upd('T2', depends_on=['T1'])
            self.assertEqual(self.sup.capacity_waits(), [])
            self.sup.upd('T2', depends_on=[], hold_reason='inspect')
            self.assertEqual(self.sup.capacity_waits(), [])
        self.sup.upd('T2', hold_reason=None)
        self.assertEqual(self.sup.capacity_waits(), [])

    def test_ready_work_orders_unblocking_and_playtest_gated_tasks_first(self):
        self.schedule_tasks(('LEAF', [], {}), ('HUB', [], {}), ('A', ['HUB'], {}), ('B', ['A'], {}),
                            ('C', ['HUB'], {}), ('GATED', [], {}), ('WEEK', ['GATED'], {}))
        self.sup.upd('C', state='superseded', superseded_by=['C2'])
        self.sup.db.execute("INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state,updated_at) "
                            "VALUES ('C2',9,'C2','codex','[\"HUB\"]','[\"src/c2/\"]','[]','queued',0)")
        self.sup.db.execute("INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state,updated_at) "
                            "VALUES ('D',10,'D','codex','[\"C\"]','[\"src/d/\"]','[]','queued',0)")
        self.sup.db.commit()
        feedback = '## Playtest 2\nRiley is waiting on WEEK.\n## Operator direction\nLEAF is urgent.\n'
        with patch.object(self.sup, 'playtest_feedback_text', return_value=feedback):
            schedule = self.sup.schedule()
            self.assertEqual(self.sup.ready_work('codex', runner.now()), ['GATED', 'HUB', 'LEAF'])
            launched = []
            with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                    patch.object(self.sup, 'launch_build', side_effect=lambda t: launched.append(t['id'])):
                self.sup.dispatch()
        self.assertEqual(launched, ['GATED'])
        scores = schedule['scores']
        self.assertEqual((scores['HUB']['dependents'], scores['HUB']['score']), (4, 40))
        self.assertEqual((scores['GATED']['playtest'], scores['GATED']['score']), (True, 110))
        self.assertEqual((scores['WEEK']['playtest'], scores['LEAF']['playtest'], scores['LEAF']['score']), (True, False, 0))
        self.assertNotIn('C', scores)
        self.assertEqual(schedule['critical_path'], ['HUB', 'A', 'B'])

    def test_playtest_gate_follows_unfinished_replacements_of_a_superseded_task(self):
        self.schedule_tasks(('LEAF', [], {}), ('GATE', [], {}))
        self.sup.upd('LEAF', state='review_pending', candidate_sha='b' * 40)
        self.sup.upd('GATE', state='superseded', superseded_by=['GATE-PART'])
        self.sup.db.execute("INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state,updated_at) "
                            "VALUES ('GATE-PART',9,'GATE-PART','codex','[]','[\"src/gp/\"]','[]','queued',0)")
        self.sup.db.commit()
        with patch.object(self.sup, 'playtest_feedback_text', return_value='## Playtest\nWaiting on GATE.\n'):
            scores = self.sup.schedule()['scores']
            self.assertEqual(self.sup.ready_work('codex', runner.now())[0], 'GATE-PART')
        self.assertEqual((scores['GATE-PART']['playtest'], scores['GATE-PART']['score'], scores['LEAF']['score']), (True, 100, 50))

    def test_reviews_and_repairs_of_high_score_tasks_precede_new_low_score_builds_with_stable_ties(self):
        self.schedule_tasks(('URGENT', [], {'provider': 'claude', 'priority': 1}), ('HUBREV', [], {}),
                            ('NEWLOW', [], {'provider': 'claude'}), ('REPAIR', [], {'provider': 'claude'}),
                            ('LOWREV', [], {}), ('NEWLOW2', [], {'provider': 'claude'}), ('TIEREPAIR', [], {'provider': 'claude'}),
                            ('X', ['HUBREV'], {}), ('Y', ['X'], {}), ('Z', ['REPAIR'], {}))
        for tid in ('HUBREV', 'LOWREV'):
            self.sup.upd(tid, state='review_pending', candidate_sha='b' * 40)
        self.sup.upd('REPAIR', attempt=1, candidate_sha='c' * 40)
        self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,created_at) VALUES ('TIEREPAIR','build','claude','finished',1)")
        self.sup.db.commit()
        with patch.object(self.sup, 'playtest_feedback_text', return_value=''):
            order = self.sup.ready_work('claude', runner.now())
            self.assertEqual(order, ['URGENT', 'HUBREV', 'REPAIR', 'LOWREV', 'TIEREPAIR', 'NEWLOW', 'NEWLOW2'])
            scores = self.sup.schedule()['scores']
            self.assertEqual([scores[t]['score'] for t in order], [1000, 70, 60, 50, 50, 0, 0])
            self.sup.upd('URGENT', state='building')
            with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                    patch.object(self.sup, 'launch_review') as review, patch.object(self.sup, 'launch_build') as build:
                self.sup.dispatch()
        self.assertEqual(review.call_args.args[0]['id'], 'HUBREV')
        self.assertNotIn('claude', [c.args[0]['provider'] for c in build.call_args_list])

    def test_operator_priority_is_validated_and_applies_to_started_tasks(self):
        self.schedule_tasks(('P', [], {}), ('Q', [], {}))
        self.sup.upd('P', state='building', attempt=1)
        for bad in ('1', True, 1001, 1.5):
            with self.subTest(priority=bad):
                (self.root / 'tasks.json').write_text(json.dumps([{'id': 'P', 'title': 'P', 'provider': 'codex',
                                                                     'depends_on': [], 'owned_paths': ['src/p/'],
                                                                     'acceptance': ['Works.'], 'priority': bad}]))
                with self.assertRaisesRegex(runner.SupervisorError, 'priority must be an integer'):
                    self.sup.cfg.load_tasks()
        self.schedule_tasks(('P', [], {'priority': -2}), ('Q', [], {}))
        self.assertEqual((self.sup.task('P')['priority'], self.sup.task('P')['state']), (-2, 'building'))
        with patch.object(self.sup, 'playtest_feedback_text', return_value=''):
            self.assertEqual(self.sup.schedule()['scores']['P']['score'], -1950)
        self.assertTrue(any(e['message'] == 'operator priority set to -2' for e in self.sup.status_data()['events']))
        self.schedule_tasks(('P', [], {}), ('Q', [], {}))
        self.assertIsNone(self.sup.task('P')['priority'])

    def test_status_shows_critical_path_and_ready_scores(self):
        self.schedule_tasks(('LEAF', [], {}), ('HUB', [], {}), ('A', ['HUB'], {}), ('GATED', [], {'provider': 'claude'}))
        with patch.object(self.sup, 'playtest_feedback_text', return_value='## Playtest\nGATED\n'):
            data = self.sup.status_data()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.sup.print_status()
        self.assertEqual(data['schedule']['critical_path'], ['HUB', 'A'])
        self.assertEqual([(r['task'], r['score']) for r in data['schedule']['ready']], [('GATED', 100), ('HUB', 10), ('LEAF', 0)])
        text = output.getvalue()
        self.assertIn('critical path: HUB -> A (2 tasks)', text)
        self.assertIn('ready GATED build score 100: 0 dependents, playtest gate; providers claude', text)
        self.assertIn('ready HUB build score 10: 1 dependents; providers codex', text)

    def test_invalid_session_limits_are_rejected(self):
        value = json.loads(self.config.read_text())
        for limit in (-1, True, 'unlimited'):
            with self.subTest(limit=limit):
                value['max_active_per_provider'] = limit
                self.config.write_text(json.dumps(value))
                with self.assertRaises(runner.SupervisorError):
                    runner.Config(self.config)

    def test_two_supervisors_share_atomic_claims_and_provider_feedback(self):
        shared = self.sup.capacity
        with shared.locked() as state:
            state['machine_max_per_provider'] = 4
        other_config = self.root / 'other.json'
        value = json.loads(self.config.read_text())
        value.update(project='other', state_dir=str(self.root / 'other-state'))
        other_config.write_text(json.dumps(value))
        other = runner.Supervisor(other_config)
        other.init()
        self.addCleanup(other.close)
        self.sup.cfg.max_active = 0
        other.cfg.max_active = 0
        with self.sup.tx():
            first, directory = self.sup.create_job(self.sup.task('T1'), 'build', 'codex', str(self.work), 1,
                                                    'prompt', runner.BUILD_SCHEMA)
        self.assertEqual(other.provider_capacity('codex')['machine_active_jobs'], 1)
        self.sup.job_upd(first, state='completing', outcome={'kind': 'rate_limit', 'error': 'capacity'})
        self.sup.process_completion(self.sup.job_row(first), self.sup.task('T1'), directory)
        for supervisor in (self.sup, other):
            view = supervisor.provider_capacity('codex')
            self.assertEqual(view['effective_limit'], 2)
            self.assertEqual(view['capacity_reason'], 'rate limit backoff')
        with shared.locked() as state:
            state['providers']['codex']['backoff_until'] = 0
        _, healthy_dir = self.job()
        other.capacity.feedback('codex', healthy_dir, 'ok', 60)
        self.assertEqual(self.sup.provider_capacity('codex')['effective_limit'], 3)
        provider = next(p for p in other.status_data()['providers'] if p['name'] == 'codex')
        self.assertEqual(provider['effective_limit'], 3)
        self.assertIn('recovering', provider['capacity_reason'])
        digest, _ = other.build_digest()
        self.assertIn('effective limit 3; recovering', digest.read_text())

    def test_status_and_digest_read_capacity_while_the_lock_is_busy(self):
        with self.sup.capacity.locked() as state:
            state['machine_max_per_provider'] = 4
            state['providers']['codex'] = {'effective_limit': 2, 'recovery_limit': 4, 'backoff_until': runner.now() + 60}
        before = self.sup.capacity.path.read_bytes()
        with self.sup.capacity.locked(), \
                patch.object(self.sup.capacity, 'locked', side_effect=AssertionError('status took capacity lock')), \
                patch.object(runner.capacity, 'process_table', side_effect=AssertionError('status ran ps')):
            provider = next(p for p in self.sup.status_data()['providers'] if p['name'] == 'codex')
            self.assertEqual(provider['effective_limit'], 2)
            self.assertEqual(provider['capacity_reason'], 'rate limit backoff')
            digest, _ = self.sup.build_digest()
            self.assertIn('effective limit 2; rate limit backoff', digest.read_text())
        self.assertEqual(self.sup.capacity.path.read_bytes(), before)

    def test_owned_paths_cannot_override_protection_or_escape(self):
        bad = runner.path_violations(['tools/autopilot.py', '../outside', 'other/file.py'],
                                     ['tools/', 'src/'], ['tools/autopilot.py'])
        self.assertEqual(len(bad), 3)

    def test_child_environment_cannot_select_paid_api_fallback(self):
        env = runner.child_env({'HOME': '/unit/home', 'PATH': '/unit/bin', 'ANTHROPIC_API_KEY': 'example',
                                'CODEX_API_KEY': 'example', 'OPENAI_BASE_URL': 'example',
                                'CLAUDECODE': '1', 'CODEX_THREAD_ID': 'example'})
        self.assertEqual(env, {'HOME': '/unit/home', 'PATH': '/unit/bin'})

    def test_idle_capacity_alert_times_ready_work_against_any_free_provider_and_resets(self):
        self.job(state='running')
        self.sup.upd('T2', depends_on=[], attempt=1)
        self.sup.cfg.idle_alert = 100
        with patch.object(runner, 'now', return_value=1000):
            self.assertNotIn('idle_capacity', self.sup.health_findings())
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        self.sup.cfg.idle_alert = 100
        with patch.object(runner, 'now', return_value=1101):
            self.assertIn('claude', self.sup.health_findings()['idle_capacity'])
            self.sup.upd('T2', hold_reason='inspect')
            self.assertNotIn('idle_capacity', self.sup.health_findings())
            self.sup.upd('T2', hold_reason=None)
            self.assertNotIn('idle_capacity', self.sup.health_findings())
        with patch.object(runner, 'now', return_value=1202), \
                patch.object(self.sup, 'provider_has_capacity', return_value=False):
            self.assertNotIn('idle_capacity', self.sup.health_findings())
        with patch.object(runner, 'now', return_value=1303):
            self.assertNotIn('idle_capacity', self.sup.health_findings())

    def test_cpu_time_parses_ps_formats(self):
        for text, seconds in (('0:01.50', 1.5), ('12:34.56', 754.56), ('1:02:03', 3723.0), ('2-01:00:00', 176400.0), ('bad', None)):
            self.assertEqual(runner.cpu_seconds(text), seconds)

    def test_stalled_job_raises_one_health_alert_with_evidence_and_no_transcript_text(self):
        job, directory = self.live_claude_job(idle_seconds=1500)
        self.sample(10.0)
        self.sample(10.4)
        with patch.object(self.sup, 'maybe_digest'):
            for _ in range(3):
                self.sup._health_next = 0
                self.sup.health_tick()
        alert = self.sup.health_alerts()['stall:%d' % job['id']]
        self.assertIn('job %d (T1 review by claude) has shown no provider activity for 25 min' % job['id'], alert)
        self.assertIn('claude transcript session.jsonl 25 bytes', alert)
        self.assertIn('process cpu 12.5s, no growth observed', alert)
        events = [e['message'] for e in self.sup.status_data()['events']]
        self.assertEqual(sum('HEALTH: job %d' % job['id'] in m for m in events), 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.sup.print_status()
            self.sup.print_status(as_json=True)
        self.assertIn('activity 25m', out.getvalue())
        self.assertNotIn('TRANSCRIPT-SECRET', out.getvalue() + ''.join(events))

    def test_idle_provider_with_ready_work_alerts_once_and_clears(self):
        self.sup.db.execute("UPDATE tasks SET updated_at=1 WHERE id='T1'")
        self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,created_at,finished_at) VALUES ('T0','build','codex','finished',1,1)")
        self.sup.db.commit()
        with patch.object(self.sup, 'maybe_digest'):
            self.sup.health_tick()
            self.sup._health_next = 0
            self.sup.health_tick()
            self.assertIn('codex has started no job', self.sup.health_alerts()['idle:codex'])
            self.assertEqual(sum('HEALTH: codex' in e['message'] for e in self.sup.status_data()['events']), 1)
            self.sup.upd('T1', state='done')
            self.sup.upd('T2', state='done')
            self.sup._health_next = 0
            self.sup.health_tick()
        self.assertEqual(self.sup.health_alerts(), {})

    def test_daily_digest_queues_one_durable_curation_task_with_independent_review(self):
        self.sup.cfg.digest_hour = 0
        self.sup.maybe_digest()
        self.sup.maybe_digest()
        tasks = [task for task in self.sup.tasks() if runner.journal.spec(self.sup, task)]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]['state'], 'queued')
        self.assertNotEqual(tasks[0]['provider'], self.sup.reviewer_for(tasks[0]))
        self.assertIn('docs/MEMORY.md', tasks[0]['owned_paths'])
        self.assertIn('memory', self.sup.status_data())

    def test_idle_alert_counts_spare_slots_and_dispatch_time(self):
        for cap, active, alert in ((1, 0, True), (2, 1, True), (1, 1, False), (0, 2, True)):
            with self.subTest(cap=cap, active=active):
                self.sup.cfg.max_active = cap
                self.sup.db.execute('DELETE FROM jobs')
                self.sup.db.execute("UPDATE tasks SET updated_at=1 WHERE id='T1'")
                for _ in range(active):
                    self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,created_at,started_at) "
                                        "VALUES ('T0','build','codex','running',1,1)")
                self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,created_at,started_at,finished_at) "
                                    "VALUES ('T0','review','codex','finished',1,1,?)", (runner.now(),))
                self.sup.db.commit()
                self.assertEqual('idle:codex' in self.sup.health_findings(), alert)
                self.sup.upd('T1', title='Newly ready work')
                self.assertNotIn('idle:codex', self.sup.health_findings())

    def test_tree_distance_alert_is_configurable_and_clears_after_sync(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.sup.upd('T1', state='blocked', approved_sha=None)
        self.sup.cfg.main_behind_alert = 1
        self.assertIn('behind:T1', self.sup.health_findings())
        self.assertEqual(self.sup.status_data()['tasks'][0]['behind_main'], 1)
        self.sup.cfg.main_behind_alert = 0
        self.assertNotIn('behind:T1', self.sup.health_findings())
        self.sup.cfg.main_behind_alert = 1
        self.sup.sync_task_trees()
        self.drain_main_sync()
        self.assertNotIn('behind:T1', self.sup.health_findings())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.sup.print_status()
        self.assertIn('tree T1 behind main: 0', output.getvalue())

    def test_dispatch_prefers_actual_nonoverlap_but_keeps_overlap_runnable(self):
        base, candidate, main = self.repair_repo()
        self.sup.upd('T1', state='blocked', owned_paths=['src/', 'tools/'])
        self.sup.upd('T2', depends_on=[], owned_paths=['src/value.py'], priority=100)
        self.sup.db.execute("INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state) "
                            "VALUES ('T3',3,'Nonoverlapping','codex','[]','[\"tools/\"]','[]','queued')")
        self.sup.db.commit()
        queue = self.sup.dispatch_queue('codex', runner.now())
        self.assertEqual([task['id'] for task, _ in queue], ['T3', 'T2'])
        self.sup.upd('T3', state='blocked')
        self.assertEqual(self.sup.dispatch_queue('codex', runner.now())[0][0]['id'], 'T2')
        (self.work / 'tools/new.py').write_text('WORKING = 1\n')
        self.assertIn('tools/new.py', self.sup.inflight_changed_files()['T1'])

    def test_daily_digest_is_written_once_per_day_with_the_needed_sections(self):
        self.sup.cfg.digest_hour = 0
        self.sup.upd('T1', state='blocked', question='Choose the starting season')
        self.sup.health_tick()
        digests = list((self.sup.state_dir / 'digests').glob('digest-*.md'))
        self.assertEqual(len(digests), 1)
        text = digests[0].read_text()
        for section in ('## Needs you', '## Progress', '## In flight and next', '## Quality', '## Capacity and uptime',
                        '## Health alerts'):
            self.assertIn(section, text)
        self.assertIn('T1: Choose the starting season', text)
        self.sup._health_next = 0
        self.sup.health_tick()
        self.assertEqual(sum(e['message'].startswith('DIGEST:') for e in self.sup.status_data()['events']), 1)

    def test_fast_check_launcher_uses_recorded_base_and_rejects_a_missing_base(self):
        cd = self.root / 'check-dir'
        cd.mkdir()
        command = ['npm', 'run', 'check:affected']
        runner.write_json(cd / 'command.json', {'pid': os.getpid(), 'start': 'verified', 'index': 0})
        for mode, base in (('fast', 'b' * 40), ('fast', None), ('full', 'b' * 40)):
            with self.subTest(mode=mode, base=base):
                runner.write_json(cd / 'meta.json', {'commands': [command],
                                  'game_check': {'index': 0, 'mode': mode, 'base_ref': base}})
                env = dict(os.environ)
                env.pop('BASE_REF', None)
                launched = []
                def execute(executable, args):
                    launched.append((args, os.environ.get('BASE_REF')))
                    raise OSError('fake exec')
                with patch.dict(os.environ, env, clear=True), patch.object(os, 'read', return_value=b'1'), \
                        patch.object(os, 'close'), patch.object(os, 'execvp', side_effect=execute), \
                        patch.object(signal, 'signal'), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc = runner.cmd_launch(str(cd), 0, 999)
                if mode == 'fast' and base is None:
                    self.assertEqual(rc, 125)
                    self.assertEqual(launched, [])
                else:
                    self.assertEqual(rc, 127)
                    self.assertEqual(launched, [(command, base if mode == 'fast' else None)])

    def test_digest_counts_executed_fast_and_full_game_checks_with_durations(self):
        cd = self.root / 'check-dir'
        cd.mkdir()
        process = Mock()
        process.wait.return_value = 0
        for mode, seconds in (('fast', 12), ('full', 120)):
            commands = [['npm', 'ci'], ['npm', 'run', 'check:affected' if mode == 'fast' else 'check']]
            runner.write_json(cd / 'meta.json', {'cwd': str(self.work), 'timeout': 30, 'commands': commands,
                              'game_check': {'index': 1, 'mode': mode}})
            with patch.object(runner, 'proc_start', return_value='Mon Nov 30 12:00:00 2026'), \
                    patch.object(runner, 'start_check_command', return_value=(process, 'verified')), \
                    patch.object(runner, 'group_alive', return_value=False), \
                    patch.object(runner, 'now', side_effect=[0, 1, 2, 3, 3 + seconds, runner.now()]):
                self.assertEqual(runner.cmd_check(str(cd)), 0)
            outcome = runner.read_json(cd / 'result.json')
            self.assertNotIn('check_mode', outcome['evidence'][0])
            self.assertEqual(outcome['evidence'][1]['check_mode'], mode)
            self.sup.db.execute('INSERT INTO checks(task_id,kind,key,state,finished_at,outcome) VALUES (?,?,?,?,?,?)',
                                ('T1', 'validate', mode, 'consumed', runner.now(), json.dumps(outcome)))
        self.sup.db.execute('INSERT INTO checks(task_id,state,finished_at,outcome) VALUES (?,?,?,?)',
                            ('T1', 'consumed', 1, json.dumps(outcome)))
        self.sup.db.commit()
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('Game checks: fast 1 (0.2 min), full 1 (2.0 min)', path.read_text())

    def test_playtested_detection_requires_a_sha_prefix_in_feedback_on_main(self):
        sha = 'abcdef0123456789' + '1' * 24
        release = self.sup.state_dir / 'releases' / sha
        release.mkdir(parents=True)
        runner.write_json(release / 'build.json', {'candidate_sha': sha, 'task': 'T1', 'playtest': True})
        local_feedback = self.sup.cfg.repo / 'docs/FEEDBACK.md'
        local_feedback.parent.mkdir(parents=True)
        local_feedback.write_text('Uncommitted feedback for ' + sha)
        for rc, text, pending in ((0, '', True), (0, sha[1:13], True), (0, sha[:6], True),
                                  (0, 'f' + sha, True), (0, sha[:12] + 'f', True),
                                  (0, 'Played `%s`: looks good.' % sha[:7], False),
                                  (0, 'Played ' + sha[:12].upper(), False), (0, sha, False), (1, sha, True)):
            with self.subTest(rc=rc, text=text), patch.object(self.sup, 'git', return_value=(rc, text, '')) as git:
                self.assertEqual(bool(self.sup.pending_playtests()), pending)
                git.assert_called_once_with(self.sup.cfg.repo, 'show', 'origin/main:docs/FEEDBACK.md', check=False)
        self.sup.cfg.raw['bundle'] = {'feedback_file': 'docs/TESTING.md'}
        with patch.object(self.sup, 'git', return_value=(0, sha[:12], '')) as git:
            self.assertEqual(self.sup.pending_playtests(), [])
            git.assert_called_once_with(self.sup.cfg.repo, 'show', 'origin/main:docs/TESTING.md', check=False)

    def test_digest_keeps_unplaytested_exports_newest_first_beyond_its_window(self):
        self.sup.cfg.raw['bundle'] = {'playtest_paths': ['src/'], 'feedback_file': 'docs/TESTING.md'}
        for sha, timestamp, playtest in (('a' * 40, 1, None), ('b' * 40, 3, True),
                                          ('c' * 40, 2, True), ('d' * 40, 4, False)):
            release = self.sup.state_dir / 'releases' / sha
            release.mkdir(parents=True)
            build = {'candidate_sha': sha, 'task': 'T1'}
            if playtest is not None:
                build.update(playtest=playtest, exported_at=timestamp)
            runner.write_json(release / 'build.json', build)
            os.utime(release / 'build.json', (timestamp, timestamp))
        self.sup.event('T1', 'PLAYTEST: duplicate old notice (' + 'a' * 12 + ')')
        with patch.object(self.sup, 'git', return_value=(0, 'Tested ' + 'c' * 12, '')) as git, \
                patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        git.assert_called_once_with(self.sup.cfg.repo, 'show', 'origin/main:docs/TESTING.md', check=False)
        needs = path.read_text().split('## Needs you', 1)[1].split('## Progress', 1)[0]
        self.assertLess(needs.index('b' * 40), needs.index('a' * 40))
        self.assertEqual(needs.count('- PLAYTEST'), 2)
        self.assertNotIn('c' * 40, needs)
        self.assertNotIn('d' * 40, needs)
        self.assertIn('docs/TESTING.md on main', needs)

    def test_operator_taste_items_count_as_human_only(self):
        runner.OPERATOR_NAMES.add('Riley')
        self.addCleanup(runner.OPERATOR_NAMES.discard, 'Riley')
        for item in ('Believability and fun of the day-to-day coaching experience',
                     "Whether the four lab feeds deliver the NFL, college and high-school 'smoke' Riley wants",
                     'Whether reading the reports feels sufficiently realistic and in depth for daily use'):
            with self.subTest(item=item):
                self.assertIn("the operator's judgment", runner.human_only_signals(item))
        self.assertEqual(runner.human_only_signals('The schedule page lists every game in date order.'), [])

    def test_first_review_is_not_limited_to_last_diff_and_records_counts(self):
        result = self.convergent_review([self.finding()])
        self.assertEqual(result['state'], 'queued')
        self.assertEqual((result['review_history'][0]['new'], result['review_history'][0]['unresolved']), (1, 0))
        self.assertEqual(result['punch_list'][0]['status'], 'unresolved')

    def test_unresolved_prior_major_still_blocks_even_if_reviewer_approves(self):
        result = self.convergent_review([self.finding()])
        prior = [{'id': result['punch_list'][0]['id'], 'status': 'unresolved', 'evidence': 'The save fixture still fails.'}]
        result = self.convergent_review([], prior=prior, verdict='approve')
        self.assertEqual(result['state'], 'queued')
        self.assertEqual((result['review_history'][-1]['new'], result['review_history'][-1]['unresolved']), (0, 1))

    def test_failed_test_names_handle_node_reporter_noise_and_unittest_subtests(self):
        text = '\x1b[31m✖ clock check (4.56ms)\x1b[0m\n✖ failing tests:\nnot ok 2 - timer\n'
        text += 'FAIL: test_clock (test_time.Clock) (mode=parallel)\n'
        self.assertEqual(runner.failed_test_names(text),
                         ['clock check', 'test_clock (test_time.Clock) (mode=parallel)', 'timer'])

    def test_question_policy_and_lease_configuration_are_validated(self):
        raw = json.loads(self.config.read_text())
        config = runner.Config(self.config)
        self.assertTrue(config.answer_worker_questions)
        self.assertEqual(config.integration_lease, 3600)
        cases = [('integration_lease_seconds', value) for value in (0, -1, True, '60', float('inf'), float('nan'))]
        cases += [('autonomy', value) for value in ([], None, {'answer_worker_questions': 'true'},
                                                   {'operator_config_keys': ['checks']})]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                self.config.write_text(json.dumps(dict(raw, **{key: value})))
                with self.assertRaises(runner.SupervisorError):
                    runner.Config(self.config)
        self.config.write_text(json.dumps(dict(raw, autonomy={'answer_worker_questions': False})))
        self.assertFalse(runner.Config(self.config).answer_worker_questions)

    def test_check_timeout_kills_descendants_that_outlive_the_command_leader(self):
        command, marker = self.descendant_command(ignore_term=True)
        cd = self.root / 'check-dir'
        cd.mkdir()
        runner.write_json(cd / 'meta.json', {'cwd': str(self.work), 'commands': [command], 'timeout': 10, 'kill_grace': 1})
        self.assertEqual(runner.cmd_check(str(cd)), 0)
        result = runner.read_json(cd / 'result.json')
        self.assertTrue(result['evidence'][-1]['timed_out'])
        descendant = int(marker.read_text())
        self.assertFalse(runner.proc_alive(descendant, None))
        self.assertFalse(runner.group_alive(runner.read_json(cd / 'command.json')['pid']))

    def test_check_command_never_runs_when_the_runner_dies_before_recording_its_identity(self):
        marker = self.root / 'ran'
        cd = self.root / 'check-dir'
        cd.mkdir()
        command = [sys.executable, '-c', 'import sys; open(sys.argv[1], "w").write("ran")', str(marker)]
        runner.write_json(cd / 'meta.json', {'cwd': str(self.work), 'commands': [command], 'timeout': 30, 'kill_grace': 1})
        launched = {}
        real_write_json = runner.write_json

        def crash_on_identity(path, data):
            if Path(path).name == 'command.json':
                launched.update(data)
                raise OSError('runner killed')
            real_write_json(path, data)
        with patch.object(runner, 'write_json', crash_on_identity), self.assertRaises(RuntimeError):
            runner.cmd_check(str(cd))
        self.wait_for(lambda: not runner.group_alive(launched['pid'], launched['start']))
        self.assertFalse(marker.exists())
        self.assertFalse((cd / 'result.json').exists())
        runner.write_json(cd / 'meta.json', {'cwd': str(self.work), 'commands': [command], 'timeout': 30, 'kill_grace': 1})
        self.assertEqual(runner.cmd_check(str(cd)), 0)
        self.assertTrue(runner.read_json(cd / 'result.json')['ok'])
        self.assertEqual(marker.read_text(), 'ran')

    def test_check_command_without_a_verified_identity_exits_unrun_without_a_result(self):
        marker = self.root / 'ran'
        cd = self.root / 'check-dir'
        cd.mkdir()
        command = [sys.executable, '-c', 'import sys; open(sys.argv[1], "w").write("ran")', str(marker)]
        runner.write_json(cd / 'meta.json', {'cwd': str(self.work), 'commands': [command], 'timeout': 30, 'kill_grace': 1})
        real_start, real_popen = runner.proc_start, runner.subprocess.Popen
        launched = []

        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            if '_launch' in args[0]:
                launched.append(child)
            return child

        with patch.object(runner, 'proc_start', side_effect=lambda pid: real_start(pid) if pid == os.getpid() else None), \
                patch.object(runner.subprocess, 'Popen', side_effect=popen), \
                self.assertRaisesRegex(RuntimeError, 'no verified process start identity'):
            runner.cmd_check(str(cd))
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0].wait(timeout=10), 125)
        self.assertFalse(marker.exists())
        self.assertFalse((cd / 'command.json').exists())
        self.assertFalse((cd / 'result.json').exists())

    def test_worktree_alert_refreshes_count_and_reports_guard_retention_reasons(self):
        trees = self.root / 'trees'
        self.sup.cfg.worktree_alert = 2
        self.sup.cfg.guard_registry = self.root / 'registry.json'
        rows = {}
        for i, disposition in enumerate(['local_ignored_files'] * 3 + ['no_matching_merged_pr', 'removed']):
            path = trees / ('unit-t%d-b1' % i)
            path.mkdir(parents=True)
            rows[str(path)] = {'path': str(path), 'disposition': disposition}
        other = self.root / 'other-trees' / 'x-b1'
        other.mkdir(parents=True)
        rows[str(other)] = {'path': str(other), 'disposition': 'local_changes'}
        self.sup.cfg.guard_registry.write_text(json.dumps(rows))
        with patch.object(self.sup, 'maybe_digest'):
            self.sup.health_tick()
            message = self.sup.health_alerts()['worktrees']
            self.assertIn('5 worktrees under', message)
            self.assertIn('top retention reasons: local_ignored_files 3, no_matching_merged_pr 1', message)
            self.assertNotIn('local_changes', message)
            for i in range(5, 8):
                (trees / ('unit-t%d-b1' % i)).mkdir()
            self.sup._health_next = 0
            self.sup.health_tick()
        self.assertIn('8 worktrees under', self.sup.health_alerts()['worktrees'])
        self.assertIn('8 worktrees under', ' '.join(q['question'] for q in self.sup.status_data()['questions']))
        self.assertEqual(sum('HEALTH: 5 worktrees' in e['message'] for e in self.sup.status_data()['events']), 1)
        self.assertFalse(any('HEALTH: 8 worktrees' in e['message'] for e in self.sup.status_data()['events']))

    def test_ownership_mode_defaults_to_declared_only_with_owned_overlap(self):
        raw = json.loads(self.config.read_text())
        self.assertEqual(runner.Config(self.config).ownership_mode, 'strict')
        for extra, mode in (({'allow_owned_overlap': True}, 'declared'),
                            ({'allow_owned_overlap': True, 'ownership_mode': 'strict'}, 'strict')):
            self.config.write_text(json.dumps(dict(raw, **extra)))
            self.assertEqual(runner.Config(self.config).ownership_mode, mode)
        self.config.write_text(json.dumps(dict(raw, ownership_mode='loose')))
        with self.assertRaises(runner.SupervisorError):
            runner.Config(self.config)
