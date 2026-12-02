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


class SetupTests(SupervisorCase):
    def test_shares_defer_dispatch_and_reach_status_digest_and_dashboard_read_only(self):
        self.sup.capacity = runner.capacity.Capacity(supervisor=self.sup.state_dir, project='autopilot')
        product = runner.capacity.Capacity(supervisor=self.root / 'football-state', project='game-project')
        with product.locked() as state:
            state['machine_max_per_provider'] = 2
        product.publish({'codex': True, 'claude': True})
        for provider in self.sup.cfg.providers:
            self.assertTrue(self.sup.capacity.reserve(provider, self.root / ('busy-' + provider)))
        self.sup.verify_login = Mock()
        self.sup.launch_build = Mock()
        self.sup.dispatch()
        self.sup.verify_login.assert_not_called()
        self.sup.launch_build.assert_not_called()
        self.assertEqual(self.sup.task('T1')['attempt'], 0)
        state = json.loads(product.path.read_text())
        self.assertTrue(state['supervisors'][str(self.sup.state_dir)]['ready']['codex'])
        before = product.path.read_bytes()
        dashboard = runner.load_sibling('dashboard')
        with product.locked(), patch.object(runner.capacity, 'process_table', side_effect=AssertionError('read ran ps')):
            status = self.sup.status_data()
            self.assertIn('slots reserved for game-project', status['capacity_waits'][0]['reason'])
            share = next(s for s in status['providers'][0]['supervisors'] if s['project'] == 'autopilot')
            self.assertEqual((share['active_jobs'], share['share_limit'], share['deferrals']), (1, 1, 1))
            path, _ = self.sup.build_digest()
            self.assertIn('share 1/1; reserved minimum 0; priority 0; ready yes; reservation deferrals 1', path.read_text())
            rendered = dashboard.render_project(dashboard.project_snapshot(self.config))
            self.assertIn('Machine capacity shares', rendered)
            self.assertIn('Reserved minimum', rendered)
            self.assertIn('slots reserved for game-project', rendered)
        self.assertEqual(product.path.read_bytes(), before)
        product.publish({'codex': False, 'claude': False})
        self.sup.verify_login.return_value = (True, 'ok')
        self.sup.dispatch()
        self.sup.launch_build.assert_called()

    def test_tick_runs_recovery_and_lends_reservations_when_environment_or_tools_block(self):
        for environment_ok, tools_ok in ((False, True), (True, False)):
            with self.subTest(environment_ok=environment_ok, tools_ok=tools_ok):
                self.assertTrue(self.sup.publish_capacity_ready())
                with contextlib.ExitStack() as stack:
                    for name in ('reload_environment', 'reload_tasks', 'reconcile_checks',
                                 'observe_activity', 'reconcile_jobs'):
                        stack.enter_context(patch.object(self.sup, name))
                    stack.enter_context(patch.object(runner.journal, 'apply_completed'))
                    stack.enter_context(patch.object(self.sup, 'environment_ready', return_value=environment_ok))
                    tools = stack.enter_context(patch.object(self.sup, 'toolchain_ready', return_value=tools_ok))
                    recovery = stack.enter_context(patch.object(runner.unblock, 'tick'))
                    dispatch = stack.enter_context(patch.object(self.sup, 'dispatch'))
                    self.sup.tick()
                recovery.assert_called_once_with(self.sup, False)
                self.assertEqual(tools.call_count, int(environment_ok))
                dispatch.assert_not_called()
                ready = json.loads(self.sup.capacity.path.read_text())['supervisors'][str(self.sup.state_dir)]['ready']
                self.assertFalse(any(ready.values()))

    def test_preflight_cli_runs_full_checks_with_mount_and_preserves_failure_tail(self):
        git, raw = self.preflight_project()
        self.mount_config(raw)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            rc = runner.main(['--config', str(self.config), 'preflight'])
        self.assertEqual(rc, 1)
        self.assertIn('fixture refuses symlinked data/private', output.getvalue())
        cd = next((self.sup.state_dir / 'preflight').iterdir())
        report = runner.read_json(cd / 'report.json')
        self.assertEqual([e['command'] for e in report['evidence']],
                         ['fixture-check ci', 'fixture-check configured', 'fixture-check full'])
        self.assertEqual(report['evidence'][-1]['rc'], 23)
        self.assertIn('removed', report['cleanup'])
        self.assertFalse(Path(runner.read_json(cd / 'tree.json')['path']).exists())
        self.assertEqual((self.private / 'save').read_text(), 'preserved')
        meta = runner.read_json(cd / 'meta.json')
        self.assertIn('autopilot_private', meta['sandbox'])
        self.assertIn('"read"', meta['sandbox'][5])

    def test_failed_environment_preflight_retains_old_settings_and_one_health_across_restart(self):
        git, raw = self.preflight_project()
        previous = self.sup.cfg.environment()
        raw['tool_paths'].insert(0, str(self.root / 'rejected-tools'))
        raw['providers']['claude']['allowed_tools'] = ['Read']
        raw['checks'] = []
        raw['game_check'] = None
        self.mount_config(raw)
        self.sup.check_config()
        self.assertEqual(self.sup.restart_keys, ['checks', 'game_check'])
        self.assertFalse(self.sup.restart_due())
        self.sup.reload_environment()
        self.assertFalse(self.sup.environment_ready())
        self.assertTrue(self.sup.paused())
        self.assertIsNone(self.sup.cfg.private_data)
        self.wait_for_preflight()
        self.assertEqual(self.sup.cfg.environment(), previous)
        self.assertNotIn(str(self.root / 'rejected-tools'), os.environ['PATH'])
        self.assertEqual(self.sup.cfg.game_check, ['fixture-check', 'full'])
        self.assertFalse(self.sup.paused())
        self.assertTrue(self.sup.restart_due())
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.wait_for_preflight()
        self.assertIsNone(self.sup.cfg.private_data)
        events = self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'HEALTH:%'").fetchall()
        self.assertEqual(len(events), 1)
        self.assertIn('report.json', events[0][0])
        self.assertEqual(self.sup.task('T1')['attempt'], 0)
        self.assertEqual(len(list((self.sup.state_dir / 'preflight').iterdir())), 1)

    def test_passing_environment_preflight_applies_only_after_existing_jobs_drain(self):
        git, raw = self.preflight_project()
        (self.root / 'repo/accept-mount').touch()
        git('add', 'accept-mount')
        git('commit', '-qm', 'accept mount')
        self.mount_config(raw)
        self.sup.check_config()
        self.assertIsNone(self.sup.restart_keys)
        self.sup.reload_environment()
        self.assertFalse(self.sup.environment_ready())
        active = json.loads(self.sup.setting('environment_preflight'))
        self.wait_for(lambda: (Path(active['check_dir']) / 'report.json').exists())
        with patch.object(self.sup, 'live_jobs', return_value=[{'id': 42}]):
            self.assertFalse(self.sup.environment_ready())
        self.assertIsNone(self.sup.cfg.private_data)
        self.wait_for_preflight()
        self.assertEqual(self.sup.cfg.private_data['path'], str(self.private))
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.reload_environment()
        self.assertTrue(self.sup.environment_ready())
        self.assertEqual(self.sup.cfg.private_data['mount'], 'data/private')
        self.assertEqual(len(list((self.sup.state_dir / 'preflight').iterdir())), 1)

    def test_mixed_config_restart_waits_for_passing_preflight_using_running_checks(self):
        git, raw = self.preflight_project()
        (self.root / 'repo/accept-mount').touch()
        git('add', 'accept-mount')
        git('commit', '-qm', 'accept mount')
        raw.update(poll_seconds=5, checks=[], game_check=None)
        self.mount_config(raw)
        self.sup.check_config()
        self.assertEqual(self.sup.restart_keys, ['checks', 'game_check', 'poll_seconds'])
        self.assertFalse(self.sup.restart_due())
        self.assertFalse(self.sup.environment_ready())
        self.assertFalse(self.sup.restart_due())
        self.wait_for_preflight()
        self.assertEqual(self.sup.cfg.private_data['mount'], 'data/private')
        self.assertEqual(self.sup.cfg.game_check, ['fixture-check', 'full'])
        self.assertTrue(self.sup.restart_due())
        self.sup.check_config()
        self.assertTrue(self.sup.restart_due())
        cd = next((self.sup.state_dir / 'preflight').iterdir())
        self.assertEqual([e['command'] for e in runner.read_json(cd / 'report.json')['evidence']],
                         ['fixture-check ci', 'fixture-check configured', 'fixture-check full'])

    def test_startup_without_environment_history_preflights_enabled_mount(self):
        git, raw = self.preflight_project()
        self.sup.db.execute("DELETE FROM settings WHERE key='environment_accepted'")
        self.sup.db.commit()
        self.mount_config(raw)
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.wait_for_preflight()
        self.assertIsNone(self.sup.cfg.private_data)
        self.assertTrue(self.sup.setting('environment_rejected'))
        self.assertEqual(self.sup.cfg.tool_paths, raw['tool_paths'])
        self.assertTrue(self.sup.toolchain_ready())

    def test_type_invalid_environment_edit_keeps_dispatch_running_with_one_health_event(self):
        self.sup.reload_environment()
        previous = self.sup.cfg.environment()
        raw = json.loads(self.config.read_text())
        raw['max_attempts'] = None
        self.config.write_text(json.dumps(raw))
        with contextlib.ExitStack() as stack:
            for name in ('reload_tasks', 'reconcile_checks', 'observe_activity', 'reconcile_jobs',
                         'integrate_one', 'import_split_plans'):
                stack.enter_context(patch.object(self.sup, name))
            stack.enter_context(patch.object(runner.journal, 'apply_completed'))
            stack.enter_context(patch.object(self.sup, 'toolchain_ready', return_value=True))
            dispatch = stack.enter_context(patch.object(self.sup, 'dispatch'))
            self.sup.tick()
            self.sup.tick()
            self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(self.sup.cfg.environment(), previous)
        self.assertEqual(self.sup.cfg.max_attempts, 3)
        self.assertIsNone(self.sup._requested_config)
        self.assertFalse(self.sup.paused())
        events = self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'HEALTH:%'").fetchall()
        self.assertEqual(len(events), 1)
        self.assertIn('config reload rejected', events[0][0])

    def test_environment_reload_recovers_when_invalid_edit_is_reverted(self):
        git, raw = self.preflight_project()
        self.sup.reload_environment()
        original = self.config.read_bytes()
        self.config.write_text('{')
        self.sup.reload_environment()
        self.config.write_bytes(original)
        self.sup.reload_environment()
        self.assertIsNotNone(self.sup._requested_config)
        self.assertTrue(self.sup.environment_ready())

    def test_restart_follows_preflight_and_does_not_apply_a_reverted_configuration(self):
        git, raw = self.preflight_project()
        original = self.config.read_bytes()
        (self.root / 'repo/accept-mount').touch()
        git('add', 'accept-mount')
        git('commit', '-qm', 'accept mount')
        self.mount_config(raw)
        self.sup.reload_environment()
        self.assertFalse(self.sup.environment_ready())
        active = self.sup.setting('environment_preflight')
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.reload_environment()
        self.assertEqual(self.sup.setting('environment_preflight'), active)
        self.config.write_bytes(original)
        self.wait_for_preflight()
        self.assertIsNone(self.sup.cfg.private_data)
        self.assertEqual(len(list((self.sup.state_dir / 'preflight').iterdir())), 1)
        report = runner.read_json(Path(json.loads(active)['check_dir']) / 'report.json')
        self.assertTrue(report['ok'])

    def test_doctor_reports_private_directory_size_and_repo_ignore_status(self):
        self.private_repo()
        self.sup.cfg.repo = self.work
        self.sup.cfg.guard = sys.executable
        for provider in self.sup.cfg.providers.values():
            provider['executable'] = sys.executable
        run_cmd = runner.run_cmd
        def doctor_command(args, **kwargs):
            return (0, '', '') if 'remote' in args else run_cmd(args, **kwargs)
        for rule, ignored in [('local/private\n', True), ('', False)]:
            (self.work / '.gitignore').write_text(rule)
            with patch.object(runner, 'run_cmd', side_effect=doctor_command), \
                    patch.object(self.sup, 'gh', return_value=(0, '{"isPrivate":true}', '')), \
                    patch.object(self.sup, 'verify_login', return_value=(True, 'unit')), \
                    patch.object(self.sup, 'toolchain_problems', return_value=[]), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                result = self.sup.doctor()
            text = output.getvalue()
            self.assertEqual(result, ignored, text)
            self.assertIn(str(self.private), text)
            self.assertIn('%d bytes' % len('{"season": 4}'), text)
            self.assertIn('gitignored=%s' % ignored, text)

    def test_worker_secret_doctor_reports_names_and_status_without_values_or_file_paths(self):
        secret, value = self.configure_worker_secrets()
        raw = json.loads(self.config.read_text())
        loose = secret.with_name('loose.env')
        loose.write_text('LOOSE_KEY=loose-fixture-value\n')
        loose.chmod(0o644)
        raw['worker_secrets'].update({'MISSING_KEY': {'file': str(secret.with_name('missing.env')), 'for': []},
                                     'LOOSE_KEY': {'file': str(loose), 'for': []}})
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        self.sup.cfg.host_guard = False
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')), \
                patch.object(self.sup, 'gh', return_value=(0, '{"isPrivate":true}', '')), \
                patch.object(self.sup, 'verify_login', return_value=(True, value)), \
                patch.object(self.sup, 'toolchain_problems', return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(self.sup.doctor())
        text = output.getvalue()
        for name, status in (('SERVICE_API_KEY', 'present'), ('MISSING_KEY', 'missing'), ('LOOSE_KEY', 'wrong-mode')):
            self.assertRegex(text, 'worker secret ' + name + r'\s+' + status)
        for forbidden in (value, 'loose-fixture-value', str(secret), str(loose)):
            self.assertNotIn(forbidden, text)

    def test_operator_change_between_dispatch_read_and_claim_prevents_launch(self):
        for state in ('queued', 'review_pending'):
            for command in ('block', 'hold', 'supersede'):
                with self.subTest(state=state, command=command):
                    self.sup.upd('T2', depends_on=[], state='done')
                    sha = 'a' * 40
                    self.sup.upd('T1', state=state, hold_reason=None, question=None, candidate_sha=sha,
                                 base_sha='b' * 40, build_worktree=str(self.work))
                    operator = runner.Supervisor(self.config).open_db()
                    def intervene(*args):
                        operator.operator_task(command, 'T1', 'operator decision', ['T2'])
                        return 'prompt'
                    try:
                        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                                patch.object(self.sup, 'fetch', return_value='b' * 40), \
                                patch.object(self.sup, 'new_tree', return_value=(str(self.work), 'review-branch')), \
                                patch.object(self.sup, 'git', return_value=sha), \
                                patch.object(self.sup, 'tree_status', return_value=''), \
                                patch.object(self.sup, 'build_prompt', side_effect=intervene), \
                                patch.object(self.sup, 'review_prompt', side_effect=intervene), \
                                patch.object(self.sup, 'spawn') as spawn:
                            self.sup.dispatch()
                        spawn.assert_not_called()
                        task = self.sup.task('T1')
                        self.assertEqual(task['state'], state if command == 'hold' else
                                         'superseded' if command == 'supersede' else 'blocked')
                        self.assertEqual(task['candidate_sha'], sha)
                        self.assertEqual(self.sup.live_jobs(), [])
                    finally:
                        operator.close()

    def test_dependencies_wait_for_integration(self):
        self.assertFalse(self.sup.deps_done(self.sup.task('T2')))
        self.sup.upd('T1', state='approved')
        self.assertFalse(self.sup.deps_done(self.sup.task('T2')))
        self.sup.upd('T1', state='done')
        self.assertTrue(self.sup.deps_done(self.sup.task('T2')))

    def test_multiple_sessions_dispatch_independent_work_without_duplicate_claims(self):
        self.job(state='running')
        self.sup.upd('T2', depends_on=[])
        for limit in (2, 0):
            with self.subTest(limit=limit):
                self.sup.cfg.max_active = limit
                self.sup.upd('T2', state='queued')
                with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                        patch.object(self.sup, 'launch_build', side_effect=lambda t: self.sup.upd(t['id'], state='building')) as launch:
                    self.sup.dispatch()
                    self.sup.dispatch()
                    launch.assert_called_once()
                    self.assertEqual(launch.call_args.args[0]['id'], 'T2')
        self.assertEqual(self.sup.task('T1')['state'], 'building')

    def test_full_preferred_provider_dispatches_to_spare_provider_and_reviews_independently(self):
        busy, _ = self.job(state='running')
        self.sup.upd('T2', depends_on=[])

        def launch(task):
            with self.sup.tx():
                self.assertTrue(self.sup.claim_task(task, 'building'))
                self.sup.create_job(task, 'build', task['provider'], str(self.work), 1, 'Build', runner.BUILD_SCHEMA)

        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build', side_effect=launch):
            self.sup.dispatch()
        task = self.sup.task('T2')
        job = self.sup.live_jobs('claude')[0]
        self.assertEqual((task['provider'], job['provider'], self.sup.reviewer_for(task)), ('claude', 'claude', 'codex'))
        self.assertEqual(self.sup.setting('provider_preference:T2'), 'codex')
        self.assertTrue(any('provider switch: codex -> claude' in e['message'] for e in self.sup.status_data()['events']))
        self.sup.sync_tasks(json.loads((self.root / 'tasks.json').read_text()))
        self.assertEqual(self.sup.task('T2')['provider'], 'claude')
        self.sup.close()
        self.sup = runner.Supervisor(self.config)
        self.sup.open_db()
        self.assertEqual(self.sup.reviewer_for(self.sup.task('T2')), 'codex')
        with self.assertRaisesRegex(runner.SupervisorError, 'actual builder'):
            self.sup.launch_review(self.sup.task('T2'), 'claude')
        for jid in (busy['id'], job['id']):
            self.sup.job_upd(jid, state='finished')
        self.sup.upd('T2', state='review_pending', candidate_sha='b' * 40)
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_review') as review:
            self.sup.dispatch()
        self.assertEqual(review.call_args.args[1], 'codex')

    def test_fallback_respects_hold_during_login_and_preserves_preference_when_capacity_exists(self):
        self.sup.upd('T1', state='done')
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build', side_effect=lambda t: self.sup.upd(t['id'], state='building')) as launch:
            self.sup.dispatch()
        self.assertEqual(launch.call_args.args[0]['provider'], 'codex')
        self.sup.upd('T2', state='queued')
        with patch.object(self.sup, 'provider_has_capacity', side_effect=lambda p: p == 'claude'), \
                patch.object(self.sup, 'verify_login', side_effect=lambda p: (self.sup.upd('T2', hold_reason='inspect') and True, 'ok')), \
                patch.object(self.sup, 'launch_build') as launch:
            self.sup.dispatch()
        launch.assert_not_called()
        self.assertEqual(self.sup.task('T2')['provider'], 'codex')
        self.assertIsNone(self.sup.setting('provider_preference:T2'))

    def test_review_priority_and_configured_capacity_apply_with_multiple_sessions(self):
        self.job(state='running')
        self.sup.cfg.max_active = 2
        self.sup.upd('T2', state='review_pending', provider='claude')
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_review') as review, patch.object(self.sup, 'launch_build') as build:
            self.sup.dispatch()
            review.assert_called_once()
            self.assertEqual(review.call_args.args[0]['id'], 'T2')
            self.assertEqual(review.call_args.args[1], 'codex')
            build.assert_not_called()
        self.sup.cfg.max_active = 1
        with patch.object(self.sup, 'verify_login') as login, patch.object(self.sup, 'launch_review') as review:
            self.sup.dispatch()
            login.assert_not_called()
            review.assert_not_called()

    def test_shared_capacity_failure_defers_dispatch_without_login_or_attempt(self):
        with patch.object(self.sup.capacity, 'snapshot', side_effect=runner.capacity.CapacityError('lock busy')), \
                patch.object(self.sup, 'verify_login') as login, patch.object(self.sup, 'launch_build') as launch:
            self.sup.dispatch()
            data = self.sup.status_data()
        login.assert_not_called()
        launch.assert_not_called()
        self.assertTrue(all(p['capacity_error'] for p in data['providers']))
        self.assertEqual(self.sup.task('T1')['attempt'], 0)

    def test_host_guard_setup_failure_releases_shared_capacity(self):
        with self.sup.capacity.locked() as state:
            state['machine_max_per_provider'] = 1
        with patch.object(runner.hostguard, 'install', side_effect=OSError('guard unavailable')):
            with self.assertRaisesRegex(OSError, 'guard unavailable'):
                with self.sup.tx():
                    self.sup.create_job(self.sup.task('T1'), 'build', 'codex', str(self.work), 1,
                                        'prompt', runner.BUILD_SCHEMA)
        self.assertEqual(self.sup.live_jobs(), [])
        self.assertEqual(self.sup.provider_capacity('codex')['machine_active_jobs'], 0)
        self.assertTrue(self.sup.capacity.reserve('codex', self.root / 'replacement-job'))

    def test_missing_check_tool_holds_work_until_it_resolves(self):
        with patch.object(self.sup, 'required_tools', return_value=['football-missing-tool']),\
                patch.object(self.sup, 'dispatch') as dispatch, patch.object(self.sup, 'integrate_one') as integrate:
            self.sup.tick()
            dispatch.assert_not_called()
            integrate.assert_not_called()
        self.assertIn('football-missing-tool', self.sup.status_data()['questions'][0]['question'])
        self.sup._toolchain = None
        with patch.object(self.sup, 'required_tools', return_value=[sys.executable]),\
                patch.object(self.sup, 'dispatch') as dispatch, patch.object(self.sup, 'integrate_one'):
            self.sup.tick()
            dispatch.assert_called_once()
        self.assertEqual(self.sup.status_data()['questions'], [])

    def test_malformed_entries_and_rejected_started_tasks_do_not_block_valid_changes(self):
        harness = str(Path(runner.__file__).parent)
        if harness not in sys.path:
            sys.path.insert(0, harness)
        import dashboard
        self.sup.upd('T1', state='done', attempt=1, base_sha='b' * 40)
        tasks = json.loads((self.root / 'tasks.json').read_text())
        tasks[0]['owned_paths'] = ['tools/']
        tasks += [{'id': 'T3', 'title': 'Valid', 'provider': 'claude', 'depends_on': [],
                   'owned_paths': ['docs/'], 'acceptance': ['x']},
                  {'id': [], 'title': 'Bad id', 'provider': 'claude', 'depends_on': [],
                   'owned_paths': ['lib/'], 'acceptance': ['x']}, 'not a task']
        self.write_tasks(tasks)
        self.sup.reload_tasks()
        self.assertEqual(self.sup.task('T3')['state'], 'queued')
        self.assertEqual(self.sup.task('T1')['state'], 'done')
        self.assertEqual(sorted(self.sup.tasks_rejected()), ['T1', 'tasks[3]', 'tasks[4]'])
        self.assertFalse(self.sup.deps_done(self.sup.task('T2')))
        snap = dashboard.project_snapshot(self.config)
        self.assertEqual(sorted(q['subject'] for q in snap['questions']), ['T1', 'tasks[3]', 'tasks[4]'])
        html = dashboard.render_project(snap)
        for reason in ('owns protected path tools/', 'entry is not an object', 'must match'):
            self.assertIn(reason, html)
        tasks[0]['owned_paths'] = ['src/']
        self.write_tasks(tasks[:3])
        self.sup.reload_tasks()
        self.assertEqual(self.sup.tasks_rejected(), {})
        self.assertTrue(self.sup.deps_done(self.sup.task('T2')))

    def test_task_file_lint_warns_without_rejecting_or_changing_dependencies(self):
        tasks = json.loads((self.root / 'tasks.json').read_text())
        tasks[0]['owned_paths'] = ['apps/web/', 'packages/engine/']
        tasks[1]['owned_paths'] = ['apps/web/screens/']
        (self.root / 'tasks.json').write_text(json.dumps(tasks))
        self.sup.reload_tasks()
        warnings = [e['message'] for e in self.sup.status_data()['events'] if 'DEPENDENCY LINT:' in e['message']]
        self.assertTrue(any('overlapping owned paths apps/web/screens/' in message for message in warnings))
        self.assertTrue(any('T1 mixes UI and engine paths while T2' in message for message in warnings))
        self.assertEqual(self.sup.task('T2')['depends_on'], ['T1'])
        self.assertFalse(self.sup.deps_done(self.sup.task('T2')))
        tasks[1]['acceptance'] = ['Use the T1 engine contract before wiring the screen.']
        self.assertFalse(any('overlapping' in message for _, message in runner.dependency_warnings(tasks)))
        tasks[0]['owned_paths'] = ['packages/contracts/']
        self.assertEqual(runner.dependency_warnings(tasks), [])

    def test_nonshrinking_rounds_queue_an_ordinary_split_before_escalation(self):
        self.convergent_review([self.finding()])
        self.sup.cfg.max_attempts = 1
        result = self.convergent_review([self.finding('New defect')], diff='+++ b/src/state.py\n@@ -8 +8 @@\n+x\n')
        self.assertEqual(result['state'], 'superseded')
        self.assertEqual(result['superseded_by'], [])
        self.assertIsNone(result['escalation'])
        split = self.sup.task('SPLIT-T1')
        self.assertEqual((split['state'], split['provider'], self.sup.reviewer_for(split)), ('queued', 'claude', 'codex'))
        self.assertEqual(split['split_plan']['sha'], result['candidate_sha'])
        self.assertFalse(self.sup.deps_done(self.sup.task('T2')))
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('Convergence T1: round 1 revise: 1 new, 0 unresolved', path.read_text())

    def test_slow_check_job_does_not_block_dispatch_of_other_ready_work(self):
        git, base, job = self.candidate_repo()
        self.sup.upd('T2', depends_on=[])
        gate = self.gated_check()
        launched = []
        def launch(task):
            launched.append(task['id'])
            self.sup.upd(task['id'], state='building')
        with patch.object(self.sup, 'toolchain_ready', return_value=True), \
                patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build', side_effect=launch):
            self.sup.tick()
            self.assertEqual(launched, ['T2'])
            self.assertEqual(self.sup.task('T1')['state'], 'building')
            self.assertEqual([c['task_id'] for c in self.sup.status_data()['check_jobs']], ['T1'])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.sup.print_status()
            self.assertIn('check job', output.getvalue())
            gate.touch()
            self.assertEqual(self.wait_for_check(self.sup)['state'], 'finished')
            self.sup.tick()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'review_pending')
        self.assertEqual(task['candidate_sha'], git('rev-parse', 'HEAD'))
        self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
        self.assertEqual(self.sup.job_row(job['id'])['state'], 'finished')
        with patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('1 of 1 (100%) ran while the loop kept dispatching', path.read_text())
