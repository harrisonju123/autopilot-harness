import importlib.util
import html
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('autopilot_dashboard', ROOT / 'harness/dashboard.py')
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)
core = dashboard.core


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-dashboard-unit-')
        self.root = Path(self.tmp.name)
        self.t = dashboard.local_midnight(time.time()) + 43200
        self.config = self.make_project('alpha', '<Alpha & Co>')

    def tearDown(self):
        self.tmp.cleanup()

    def make_project(self, name, display):
        state = self.root / name / 'state'
        state.mkdir(parents=True)
        config = self.root / name / 'config.json'
        config.write_text(json.dumps({'project': name, 'display_name': display, 'operator': 'Riley', 'state_dir': str(state),
                                      'mac_notifications': True,
                                      'milestones': [{'name': 'Weekly loop', 'tasks': ['T2']},
                                                     {'name': 'Labs', 'tasks': ['T1']}],
                                      'bundle': {'playtest_paths': ['apps/web/']}}))
        db = sqlite3.connect(str(state / 'autopilot.sqlite3'))
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(core.SCHEMA_SQL)
        task = ('INSERT INTO tasks(id, ord, title, provider, state, question, pr_number, pr_url, merged_sha, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)')
        db.execute(task, ('T1', 1, 'Build <script>alert(1)</script>', 'claude', 'blocked',
                          'HARNESS BUG: Which <b>path</b> & "why"?', None, None, None, self.t - 50))
        db.execute(task, ('T2', 2, 'Render pitch', 'codex', 'building', None, None, None, None, self.t))
        db.execute(task, ('T3', 3, 'Merged work', 'codex', 'done', None, 41,
                          'https://github.com/o/r/pull/41', 'a' * 40, self.t - 100))
        db.execute(task, ('T4', 4, 'Evil link', 'codex', 'done', None, 42, 'javascript:alert(1)', 'b' * 40, self.t - 200))
        db.execute('INSERT INTO jobs(task_id, kind, provider, attempt, state, created_at, started_at) VALUES (?,?,?,?,?,?,?)',
                   ('T2', 'build', 'codex', 1, 'running', self.t - 7300, self.t - 7200))
        db.execute('INSERT INTO jobs(task_id, kind, provider, attempt, state, created_at, started_at, finished_at) '
                   'VALUES (?,?,?,?,?,?,?,?)', ('T3', 'review', 'claude', 1, 'done', self.t - 900, self.t - 900, self.t - 800))
        db.execute("UPDATE tasks SET owned_paths='[\"apps/web/view.ts\"]' WHERE id IN ('T2','T3')")
        db.execute('INSERT INTO jobs(task_id,kind,provider,state,started_at,finished_at) VALUES (?,?,?,?,?,?)',
                   ('T3', 'build', 'codex', 'done', self.t - 1000, self.t - 500))
        db.execute('INSERT INTO settings(key, value) VALUES (?,?)',
                   ('planner_status', json.dumps({'state': 'drafting', 'reason': 'claude is drafting P001'})))
        db.execute('INSERT INTO events(at, task_id, message) VALUES (?,?,?)',
                   (self.t - 10, None, 'DIGEST: 2 needs-you, 3 done, 4 approvals, 1 revision requests, 0 alerts; /x/digest.md'))
        db.commit()
        db.close()
        (state / 'heartbeat.json').write_text(json.dumps({'pid': os.getpid(), 'at': self.t - 30, 'paused': False}))
        return config

    def test_render_shows_blocked_questions_live_jobs_merges_and_escapes(self):
        page = dashboard.render([self.config], t=self.t)
        self.assertIn('&lt;Alpha &amp; Co&gt;', page)
        self.assertIn('HARNESS BUG: Which &lt;b&gt;path&lt;/b&gt; &amp; &quot;why&quot;?', page)
        self.assertIn('Build &lt;script&gt;alert(1)&lt;/script&gt;', page)
        self.assertNotIn('<script', page)
        self.assertNotIn('<b>path</b>', page)
        self.assertNotIn('href="javascript:', page)
        self.assertIn('Live jobs (1)', page)
        self.assertIn('Render pitch', page)
        self.assertIn('2h 00m', page)
        self.assertIn('<a href="https://github.com/o/r/pull/41">#41</a>', page)
        self.assertIn('drafting', page)
        self.assertIn('<b>4</b>approvals', page)
        self.assertNotRegex(page, r'(src|href)="(https?:)?//(?!github\.com/o/r/pull/41")')

    def test_flaky_and_broken_checks_show_counts_evidence_and_pause_in_readonly_views(self):
        cfg = json.loads(self.config.read_text())
        db = sqlite3.connect(cfg['state_dir'] + '/autopilot.sqlite3')
        records = {
            'flaky:clock': {'test': 'test_<clock>', 'command': ['node', '--test'], 'count': 3,
                            'recent': [self.t - 86401, self.t - 100, self.t],
                            'evidence': {'checks': ['/checks/clock'], 'tail': '<script>bad</script>'}},
            'broken_check:main': {'active': True, 'command': ['npm', 'run', 'check'], 'signature': 'main',
                                  'evidence': {'checks': ['/checks/base']}},
        }
        db.executemany('INSERT INTO settings(key,value) VALUES (?,?)', [(k, json.dumps(v)) for k, v in records.items()])
        db.commit()
        db.close()
        before = self.snapshot(Path(cfg['state_dir']))
        snap = dashboard.project_snapshot(self.config, t=self.t)
        self.assertEqual(len(snap['flaky_checks'][0]['recent']), 2)
        page = dashboard.render([self.config], t=self.t)
        self.assertIn('test_&lt;clock&gt;', page)
        self.assertIn('<td>3</td><td>2</td>', page)
        self.assertIn('/checks/base', page)
        self.assertIn('&lt;script&gt;bad&lt;/script&gt;', page)
        brief = dashboard.brief([snap])
        self.assertIn('test_<clock> x3 (24h 2)', brief)
        self.assertIn('MAIN BROKEN: npm run check', brief)
        self.assertEqual(before, self.snapshot(Path(cfg['state_dir'])))

    def migrate_questions(self, jobs=True):
        self.change_state(
            'CREATE TABLE questions(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, question TEXT, '
            'asker TEXT, asked_at REAL, state TEXT NOT NULL, answered_at REAL, answered_by TEXT, class TEXT, answer TEXT, '
            'assumed INTEGER DEFAULT 0, launch_failures INTEGER DEFAULT 0, sla_at REAL, notified INTEGER DEFAULT 0)')
        if jobs:
            self.change_state('ALTER TABLE jobs ADD COLUMN question_id INTEGER')

    def test_unmigrated_and_partially_migrated_pages_keep_existing_content(self):
        baseline = dashboard.render([self.config], t=self.t)
        self.assertNotIn('State unavailable', baseline)
        self.assertIn('<th>Subject</th><th>Question</th>', baseline)
        self.assertNotIn('Questions answered in 24h:', baseline)
        self.assertNotIn('Assumptions (assumed, revisit)', baseline)
        self.assertNotIn('answers', dashboard.project_snapshot(self.config, self.t))
        self.migrate_questions(jobs=False)
        self.change_state("INSERT INTO questions(task_id,state,asked_at) VALUES ('T1','open',?)", (self.t - 5400,))
        self.assertEqual(baseline, dashboard.render([self.config], t=self.t))
        self.change_state('DROP TABLE questions')
        self.change_state('ALTER TABLE jobs ADD COLUMN question_id INTEGER')
        self.assertEqual(baseline, dashboard.render([self.config], t=self.t))

    def test_questions_show_tracked_age_sla_and_untracked_fallbacks(self):
        self.migrate_questions()
        self.change_state("INSERT INTO questions(task_id,asker,asked_at,state,sla_at) VALUES ('T1','claude',?,'open',?)",
                          (self.t - 5400, self.t - 4800))
        self.change_state("UPDATE tasks SET state='blocked',question='Untracked',updated_at=? WHERE id='T2'",
                          (self.t - 1800,))
        self.change_state("INSERT INTO settings(key,value) VALUES ('toolchain_question','Missing tool')")
        state = self.root / 'alpha' / 'state'
        before = self.snapshot(state)
        page = dashboard.render([self.config], t=self.t)
        self.assertNotIn('State unavailable', page)
        self.assertIn('<th>Subject</th><th>Age</th><th>Status</th><th>Question</th>', page)
        self.assertIn('<td>1h 30m</td><td>answer job pending; past SLA</td>', page)
        self.assertIn('<td>30m</td><td></td><td><pre>Untracked</pre>', page)
        self.assertIn('<td>-</td><td></td><td><pre>Missing tool</pre>', page)
        self.assertIn('0 by deterministic, 0 by answer job, 0 by recommendation, 0 by operator; '
                      'median time to answer n/a', page)
        self.assertIn('Assumptions (assumed, revisit) (0)', page)
        self.assertEqual(before, self.snapshot(state))

    def test_question_status_uses_only_live_answer_jobs_and_waiting_takes_precedence(self):
        self.migrate_questions()
        self.change_state("INSERT INTO questions(id,task_id,asked_at,state) VALUES (1,'T1',?,'open')", (self.t - 300,))
        self.change_state("INSERT INTO jobs(task_id,kind,provider,state,question_id) VALUES ('T1','answer','codex','done',1)")
        for state in ('launching', 'running', 'completing'):
            with self.subTest(state=state):
                self.change_state("UPDATE jobs SET state=? WHERE kind='answer'", (state,))
                page = dashboard.render([self.config], t=self.t)
                self.assertIn('<td>5m</td><td>answer job running</td>', page)
        self.change_state("UPDATE questions SET state='waiting'")
        self.assertIn('<td>5m</td><td>waiting for Riley</td>', dashboard.render([self.config], t=self.t))
        self.change_state("UPDATE questions SET state='open'")
        for sql in ("UPDATE jobs SET question_id=2 WHERE kind='answer'",
                    "UPDATE jobs SET question_id=1,state='done' WHERE kind='answer'",
                    "UPDATE jobs SET kind='review',state='running' WHERE question_id=1"):
            with self.subTest(sql=sql):
                self.change_state(sql)
                self.assertIn('<td>5m</td><td>answer job pending</td>', dashboard.render([self.config], t=self.t))

    def test_answer_metrics_use_answer_time_window_states_sources_and_median(self):
        self.migrate_questions()
        rows = [
            ('answered', 'deterministic', self.t - 86400 - 60, self.t - 86400),
            ('answered', 'answer_job', self.t - 1000, self.t - 700),
            ('answered', 'recommendation', self.t - 800, self.t - 200),
            ('overridden', 'operator', self.t - 900, self.t),
            ('answered', 'operator', self.t - 90000, self.t - 86401),
            ('answered', 'operator', self.t - 90000, self.t + 1),
            ('open', 'operator', self.t - 500, self.t - 100),
            ('waiting', 'operator', self.t - 500, self.t - 100),
        ]
        for state, source, asked, answered in rows:
            self.change_state('INSERT INTO questions(task_id,state,answered_by,asked_at,answered_at) VALUES (?,?,?,?,?)',
                              ('T2', state, source, asked, answered))
        page = dashboard.render([self.config], t=self.t)
        self.assertNotIn('State unavailable', page)
        self.assertIn('1 by deterministic, 1 by answer job, 1 by recommendation, 1 by operator; '
                      'median time to answer 7m', page)
        self.change_state("INSERT INTO questions(task_id,state,answered_by,asked_at,answered_at) "
                          "VALUES ('T2','answered','deterministic',?,?)", (self.t - 120, self.t))
        snap = dashboard.project_snapshot(self.config, self.t)
        self.assertEqual(snap['answers']['median_answer_seconds'], 300)
        self.assertIn('2 by deterministic, 1 by answer job, 1 by recommendation, 1 by operator; '
                      'median time to answer 5m', dashboard.render([self.config], t=self.t))

    def test_assumptions_escape_and_redact_product_answers_and_shell_quote_override(self):
        self.migrate_questions()
        task = "T2's <choice>; $(touch nope)"
        answer = '<script>alert("choice")</script> & sk-testsecret12345'
        self.change_state('INSERT INTO questions(task_id,asked_at,state,answered_at,answered_by,class,answer,assumed) '
                          "VALUES (?,?,'answered',?,'answer_job','product',?,1)",
                          (task, self.t - 90000, self.t - 87000, answer))
        for state, kind, assumed in (('overridden', 'product', 1), ('answered', 'technical', 1),
                                     ('answered', 'product', 0), ('open', 'product', 1)):
            self.change_state('INSERT INTO questions(task_id,state,class,assumed,answer) VALUES (?,?,?,?,?)',
                              ('T2', state, kind, assumed, 'Excluded assumption'))
        config = self.config.with_name("config's choice.json")
        config.write_bytes(self.config.read_bytes())
        harness = self.root / "Harness's release" / 'harness'
        with mock.patch.object(dashboard, 'HARNESS', harness):
            page = dashboard.render([config], t=self.t)
        self.assertNotIn('State unavailable', page)
        section = page.split('Assumptions (assumed, revisit) (1)', 1)[1].split('<h3>Merged today', 1)[0]
        self.assertIn(html.escape(task), section)
        self.assertIn(core.iso(self.t - 87000), section)
        self.assertIn('&lt;script&gt;alert(&quot;choice&quot;)&lt;/script&gt; &amp; [REDACTED]', section)
        self.assertNotIn('sk-testsecret12345', page)
        self.assertNotIn('<script', page)
        self.assertNotIn('Excluded assumption', section)
        command = html.unescape(re.findall(r'<pre>(.*?)</pre>', section, re.S)[1])
        self.assertEqual(shlex.split(command), ['python3', str(harness / 'autopilot.py'), '--config',
                                               str(config.resolve()), 'override', task, 'ANSWER'])
        self.assertNotRegex(page, r'(src|href)="(https?:)?//(?!github\.com/o/r/pull/41")')

    def test_live_job_shows_activity_age_from_claude_transcript(self):
        projects, worktree = self.root / 'claude-projects', self.root / 'wt'
        worktree.mkdir()
        session = projects / core.re.sub(r'[^A-Za-z0-9]', '-', str(worktree)) / 'session.jsonl'
        session.parent.mkdir(parents=True)
        session.write_text('{"text": "transcript secret"}\n')
        os.utime(session, (self.t - 60, self.t - 60))
        cfg = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(dict(cfg, claude_projects_dir=str(projects))))
        db = sqlite3.connect(cfg['state_dir'] + '/autopilot.sqlite3')
        db.execute("UPDATE jobs SET provider='claude', worktree=?, started_at=? WHERE state='running'",
                   (str(worktree), self.t - 3000))
        db.commit()
        db.close()
        job = dashboard.project_snapshot(self.config, t=self.t)['live_jobs'][0]
        self.assertEqual(job['activity']['age_seconds'], 60)
        self.assertEqual(int(job['age']), 3000)
        page = dashboard.render([self.config], t=self.t)
        self.assertIn('Last activity', page)
        self.assertIn('<td>50m</td><td>1m ago', page)
        self.assertIn('claude transcript session.jsonl', page)
        self.assertNotIn('transcript secret', page)

    def snapshot(self, state):
        files = {p.name: p.read_bytes() for p in state.iterdir()
                 if p.is_file() and not p.name.endswith(('-shm', '-wal'))}
        db = sqlite3.connect(str(state / 'autopilot.sqlite3'))
        try:
            dump = list(db.iterdump())
        finally:
            db.close()
        return files, dump

    def test_rendering_does_not_write_state_and_reports_missing_projects(self):
        state = self.root / 'alpha' / 'state'
        before = self.snapshot(state)
        missing = self.root / 'gone.json'
        missing.write_text(json.dumps({'project': 'gone', 'state_dir': str(self.root / 'nowhere')}))
        uris = []
        real_connect = sqlite3.connect

        def connect(database, *args, **kwargs):
            uris.append((database, kwargs.get('uri')))
            return real_connect(database, *args, **kwargs)

        with mock.patch.object(dashboard.sqlite3, 'connect', connect):
            page = dashboard.render([self.config, missing], t=self.t)
        self.assertIn('State unavailable', page)
        self.assertFalse((self.root / 'nowhere').exists())
        self.assertTrue(uris)
        for database, uri in uris:
            self.assertTrue(uri)
            self.assertTrue(database.startswith('file:') and database.endswith('?mode=ro'), database)
        self.assertEqual(before, self.snapshot(state))

    def change_state(self, sql, args=()):
        db = sqlite3.connect(str(self.root / 'alpha' / 'state' / 'autopilot.sqlite3'))
        try:
            with db:
                db.execute(sql, args)
        finally:
            db.close()

    def export(self, sha, tid='T2', ui=True):
        self.change_state('UPDATE tasks SET state=?, approved_sha=?, owned_paths=? WHERE id=?',
                          ('done', sha, json.dumps(['apps/web/view.ts' if ui else 'engine/sim.py']), tid))
        path = self.root / 'alpha' / 'state' / 'releases' / sha
        (path / 'web').mkdir(parents=True)
        (path / 'web' / 'index.html').write_text('<html></html>')
        (path / 'build.json').write_text(json.dumps({'candidate_sha': sha, 'task': tid}))
        return path

    def test_section_order_remaining_steps_and_only_todays_merges(self):
        self.change_state("UPDATE tasks SET hold_reason='Needs persistent private pack' WHERE id='T1'")
        self.change_state("UPDATE tasks SET updated_at=? WHERE id='T4'", (self.t - 86400,))
        page = dashboard.render([self.config], t=self.t)
        headings = ['<h3>Milestones', '<h3>Waiting on Riley', '<h3>Merged today',
                    '<h3>Running', '<h3>Harness health']
        positions = [page.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('T2: Render pitch (building)', page)
        self.assertIn('Weekly loop', page)
        self.assertIn('Needs persistent private pack', page)
        self.assertIn('HARNESS BUG: Which', page)
        self.assertIn('Merged today (1)', page)
        self.assertNotIn('Evil link', page)

    def test_render_reloads_live_state_and_eta_without_caching(self):
        first = dashboard.render([self.config], t=self.t, refresh=120)
        self.assertIn('content="120"', first)
        self.change_state("UPDATE tasks SET title='Playable pitch', state='done', updated_at=? WHERE id='T2'",
                          (self.t + 1,))
        second = dashboard.render([self.config], t=self.t + 1)
        self.assertNotIn('T2: Render pitch (building)', second)
        self.assertIn('Weekly loop</td><td>complete', second)
        self.assertIn('Playable pitch', second)

    def test_brief_cli_keeps_all_top_sections_under_ten_lines_and_flattens_recorded_newlines(self):
        self.change_state("UPDATE tasks SET question=? WHERE id='T1'", ('Choose\na\ndirection',))
        configs = [self.config] + [self.make_project('p%d' % i, 'Project\n%d' % i) for i in range(10)]
        args = [arg for config in configs for arg in ('--config', str(config))] + ['status', '--brief']
        with mock.patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(dashboard.main(args), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 9)
        labels = ['Milestones:', 'Waiting on Riley:', 'Merged today:', 'Running:', 'Harness health:']
        self.assertEqual([lines[0].index(label) for label in labels],
                         sorted(lines[0].index(label) for label in labels))
        self.assertIn('Weekly loop', lines[0])
        self.assertIn('steps T2', lines[0])
        self.assertIn('Choose a direction', lines[0])
        self.assertIn('3 more projects', lines[-1])

    def test_tick_sends_completion_once_and_retries_failed_delivery_without_writing_supervisor_state(self):
        output = self.root / 'dashboard.html'
        state = self.root / 'alpha' / 'state'
        with mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            dashboard.tick([self.config], output, self.t)
            notify.assert_not_called()
        self.change_state("UPDATE tasks SET state='done', updated_at=? WHERE id='T2'", (self.t + 30,))
        before = self.snapshot(state)
        with mock.patch.object(dashboard, 'notify', return_value=False) as notify:
            dashboard.tick([self.config], output, self.t + 60)
            self.assertEqual(notify.call_count, 1)
        with mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            dashboard.tick([self.config], output, self.t + 120)
            dashboard.tick([self.config], output, self.t + 180)
            self.assertEqual(notify.call_count, 1)
            self.assertIn('Milestone complete: Weekly loop', notify.call_args.args[1])
        self.assertEqual(before, self.snapshot(state))

    def test_slip_baseline_survives_ticks_and_restart_without_routine_notices(self):
        output = self.root / 'dashboard.html'
        snap = dashboard.project_snapshot(self.config, self.t)
        goal = snap['milestones'][0]
        goal.update(eta=[self.t + 600, self.t + 1200], seconds=[600, 1200], reasons=[])
        with mock.patch.object(dashboard, 'snapshots', return_value=[snap]), \
                mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            dashboard.tick([self.config], output, self.t)
            snap['at'] = self.t + 120
            goal['eta'][1] = self.t + 1800
            dashboard.tick([self.config], output, snap['at'])
            notify.assert_not_called()
            snap['at'] = self.t + 240
            goal['eta'][1] += 1
            dashboard.tick([self.config], output, snap['at'])
            self.assertEqual(notify.call_count, 1)
            self.assertIn('ETA slipped by more than 50%', notify.call_args.args[1])
            snap['at'] = self.t + 360
            dashboard.tick([self.config], output, snap['at'])
            self.assertEqual(notify.call_count, 1)
            snap['at'] = self.t + 480
            goal['eta'][1] = self.t + 2582
            dashboard.tick([self.config], output, snap['at'])
            self.assertEqual(notify.call_count, 2)

    def test_disabled_notifications_do_not_consume_slips_and_old_latch_is_ignored(self):
        snap = dashboard.project_snapshot(self.config, self.t)
        goal = snap['milestones'][0]
        goal.update(eta=[self.t + 600, self.t + 1200], seconds=[600, 1200], reasons=[])
        record = dashboard.notification_events([snap], {})
        previous = next(iter(record['projects'][snap['config']]['milestones'].values()))
        previous['slip_notified'] = True
        snap.update(at=self.t + 120, notifications=False)
        goal['eta'][1] = self.t + 1801
        dashboard.notification_events([snap], record)
        self.assertEqual(record['pending'], [])
        self.assertEqual(previous['eta_upper'], self.t + 1200)
        snap['notifications'] = True
        dashboard.notification_events([snap], record)
        self.assertEqual(len(record['pending']), 1)

    def test_exhausted_cycle_has_unknown_eta_without_one_minute_slip_notices(self):
        output = self.root / 'dashboard.html'
        with mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            for delta in (0, 31, 120, 240):
                dashboard.tick([self.config], output, self.t + delta)
            notify.assert_not_called()
        self.assertIn('T2 has exhausted its measured p75 cycle time', output.read_text())

    def test_exports_are_not_lost_between_ticks_and_engine_exports_do_not_notify(self):
        output = self.root / 'dashboard.html'
        with mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            dashboard.tick([self.config], output, self.t)
            self.export('a' * 40, 'T3')
            self.export('b' * 40, 'T4', ui=False)
            self.export('c' * 40, 'T1')
            dashboard.tick([self.config], output, self.t + 1)
            texts = [call.args[1] for call in notify.call_args_list]
            builds = [text for text in texts if text.startswith('Playable build exported')]
            self.assertEqual(len(builds), 2)
            for text in builds:
                self.assertIn('python3 -m http.server', text)
                self.assertIn('--directory', text)
                self.assertIn('http://127.0.0.1:8000/', text)
                self.assertNotIn('b' * 12, text)
            count = notify.call_count
            dashboard.tick([self.config], output, self.t + 2)
            self.assertEqual(notify.call_count, count)

    def test_notification_history_is_preserved_on_missing_state_or_corruption(self):
        output = self.root / 'dashboard.html'
        with mock.patch.object(dashboard, 'notify', return_value=True):
            dashboard.tick([self.config], output, self.t)
        record = output.with_name(output.name + '.notifications.json')
        before = record.read_bytes()
        missing = self.root / 'missing.json'
        missing.write_text(json.dumps({'state_dir': str(self.root / 'missing')}))
        with mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            dashboard.tick([missing], output, self.t + 1)
            notify.assert_not_called()
        self.assertEqual(record.read_bytes(), before)
        record.write_text('{broken')
        with self.assertRaisesRegex(ValueError, 'preserved'):
            dashboard.tick([self.config], output, self.t + 2)
        self.assertEqual(record.read_text(), '{broken')

    def test_notification_opt_out_also_stops_pending_deliveries(self):
        output = self.root / 'dashboard.html'
        with mock.patch.object(dashboard, 'notify', return_value=False):
            dashboard.tick([self.config], output, self.t)
            self.change_state("UPDATE tasks SET state='done' WHERE id='T2'")
            dashboard.tick([self.config], output, self.t + 1)
        config = json.loads(self.config.read_text())
        config['mac_notifications'] = False
        self.config.write_text(json.dumps(config))
        with mock.patch.object(dashboard, 'notify', return_value=True) as notify:
            dashboard.tick([self.config], output, self.t + 2)
            notify.assert_not_called()

    def test_install_writes_and_loads_only_dashboard_agent_and_is_idempotent(self):
        output = self.root / 'dashboard.html'
        responses = [mock.Mock(returncode=1), mock.Mock(returncode=0), mock.Mock(returncode=0)]
        with mock.patch.object(dashboard.Path, 'home', return_value=self.root), \
                mock.patch.object(dashboard.subprocess, 'run', side_effect=responses) as run:
            path = dashboard.install([self.config], output)
            self.assertEqual(dashboard.install([self.config], output), path)
        definition = plistlib.loads(path.read_bytes())
        self.assertEqual(definition['StartInterval'], 120)
        self.assertTrue(definition['RunAtLoad'])
        self.assertIn('tick', definition['ProgramArguments'])
        self.assertIn(str(self.config.resolve()), definition['ProgramArguments'])
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['print', 'bootstrap', 'print'])
        self.assertTrue(output.is_file())

    def test_serve_rejects_foreign_host_headers(self):
        import http.client
        import threading
        server = dashboard.make_server([self.config])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        for host, status in (('rebound.example:%d' % port, 403), ('127.0.0.1:%d' % port, 200)):
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
            connection.request('GET', '/', headers={'Host': host})
            self.assertEqual(connection.getresponse().status, status)
            connection.close()

    def test_install_replaces_a_changed_dashboard_definition_and_reports_bootstrap_failure(self):
        output = self.root / 'dashboard.html'
        with mock.patch.object(dashboard.Path, 'home', return_value=self.root), \
                mock.patch.object(dashboard.subprocess, 'run', side_effect=[mock.Mock(returncode=1), mock.Mock(returncode=0)]):
            path = dashboard.install([self.config], output)
        self.assertEqual(path.name, 'com.autopilot.dashboard.plist')
        path.write_bytes(plistlib.dumps({'Label': 'com.autopilot.dashboard',
                                        'ProgramArguments': ['python3', 'dashboard.py', 'once', '--output', str(output)],
                                        'StartInterval': 120}))
        with mock.patch.object(dashboard.Path, 'home', return_value=self.root), \
                mock.patch.object(dashboard.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run:
            dashboard.install([self.config], output)
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['print', 'bootout', 'bootstrap'])
        self.assertEqual(run.call_args_list[1].args[0][-1],
                         'gui/%d/com.autopilot.dashboard' % os.getuid())
        self.assertEqual(list(path.parent.glob('*.plist')), [path])
        path.unlink()
        failure = dashboard.subprocess.CalledProcessError(1, 'launchctl bootstrap')
        with mock.patch.object(dashboard.Path, 'home', return_value=self.root), \
                mock.patch.object(dashboard.subprocess, 'run', side_effect=[mock.Mock(returncode=1), failure]), \
                self.assertRaises(dashboard.subprocess.CalledProcessError):
            dashboard.install([self.config], output)
        self.assertTrue(path.is_file())

    def test_install_default_preserves_manual_dashboard_location(self):
        with mock.patch.object(dashboard.Path, 'home', return_value=self.root), \
                mock.patch.object(dashboard, 'install') as install, \
                mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(dashboard.main(['--config', str(self.config), 'install']), 0)
        self.assertEqual(install.call_args.args[1],
                         str(self.root / 'Library/Application Support/Autopilot/dashboard.html'))



if __name__ == '__main__':
    unittest.main()
