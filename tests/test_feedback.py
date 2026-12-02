import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'harness'))
import autopilot as core
import feedback
import intake
import ops

T = 1_800_000_000.0
FEEDBACK_MD = """# Feedback

## 2026-11-29 playtest of abc1234
The season screen freezes after week 3 in apps/web/season.ts.

## [low] Colors
Team colors look washed out.

## Empty heading
"""
LAB_EXPORT = {'build': 'abc1234', 'feedback': [
    {'note': 'Kickoff animation skips', 'severity': 'major', 'file': 'apps/web/kickoff.ts:10'},
    'Crowd noise is too loud']}


def git(repo, *args):
    subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-feedback-test-')
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'home')})
        self.env.start()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'Test')
        self.commit({'docs/FEEDBACK.md': FEEDBACK_MD,
                     'reports/ai-playtest/run1.json': json.dumps({'findings': [
                         {'title': 'AI never punts on 4th and 20', 'severity': 'high', 'path': 'packages/engine/ai.ts'}]}),
                     'reports/balance/latest.md': '# Balance\n\n- [critical] Run game wins 90% of drives\n- Kickers are slightly weak\n'})
        self.lab_dir = self.root / 'lab'
        self.lab_dir.mkdir()
        (self.lab_dir / 'session.json').write_text(json.dumps(LAB_EXPORT))
        self.crash_dir = self.root / 'crashes'
        self.crash_dir.mkdir()
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'test', 'display_name': 'Test', 'operator': 'Riley', 'repo': str(self.repo), 'github_repo': 'owner/test',
            'base_branch': 'main', 'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'),
            'guard': '/bin/true', 'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False,
            'protected_paths': ['docs/PRODUCT.md', 'autopilot/'], 'service_label': 'com.test.sup',
            'heartbeat_label': 'com.test.beat',
            'feedback': {'playtest_dirs': [str(self.lab_dir)],
                         'findings': [{'source': 'ai_playtest', 'path': 'reports/ai-playtest/*.json'},
                                      {'source': 'balance', 'path': 'reports/balance/*.md'}]}}))
        (self.root / 'tasks.json').write_text(json.dumps([
            {'id': 'F001', 'title': 'Season screen', 'provider': 'codex', 'depends_on': [],
             'owned_paths': ['apps/web/'], 'acceptance': ['works']},
            {'id': 'F002', 'title': 'Engine AI', 'provider': 'claude', 'depends_on': [],
             'owned_paths': ['packages/engine/'], 'acceptance': ['works']}]))
        self.sup = core.Supervisor(self.config)
        self.sup.init()
        self.ops_cfg = dict(ops.DEFAULTS, configs=[str(self.config)], selfhost=str(self.config),
                            crash_dirs=[str(self.crash_dir)])

    def tearDown(self):
        self.sup.close()
        self.env.stop()
        self.tmp.cleanup()

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'fixture')
        git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')

    def run_pass(self, t=T):
        return feedback.project_pass(self.sup, self.ops_cfg, t, {})

    def rows(self, **where):
        rows = [dict(r) for r in self.sup.db.execute('SELECT * FROM feedback_items ORDER BY id')]
        return [r for r in rows if all(r[k] == v for k, v in where.items())]

    def one(self, fragment):
        found = [r for r in self.rows() if fragment in r['title']]
        self.assertEqual(len(found), 1, [r['title'] for r in self.rows()])
        return found[0]

    def seed_operational_sources(self):
        db = self.sup.db
        db.execute("INSERT INTO followups(at,task_id,sha,severity,file,detail) VALUES (?,?,?,?,?,?)",
                   (T, 'F002', 'a' * 40, 'host_app', 'packages/engine/run.ts:4', 'Job launched Chrome directly'))
        db.execute("INSERT INTO followups(at,task_id,sha,severity,file,detail) VALUES (?,?,?,?,?,?)",
                   (T, 'F009', 'b' * 40, 'minor', 'tools/x.mjs:1', 'Rename a local variable'))
        db.execute('INSERT INTO lessons(at,task_id,source,scope,text) VALUES (?,?,?,?,?)',
                   (T, 'F001', 'build', '', 'Run unit tests from inside tests/'))
        db.execute('INSERT INTO lesson_occurrences(lesson_id,task_id,source,at) VALUES (1,?,?,?)', ('F001', 'build', T))
        db.execute('INSERT INTO lesson_occurrences(lesson_id,task_id,source,at) VALUES (1,?,?,?)', ('F002', 'review', T))
        db.execute('INSERT INTO lessons(at,task_id,source,scope,text) VALUES (?,?,?,?,?)', (T, 'F001', 'build', '', 'One-off'))
        db.execute('INSERT INTO lesson_occurrences(lesson_id,task_id,source,at) VALUES (2,?,?,?)', ('F001', 'build', T))
        db.execute("INSERT INTO settings(key,value) VALUES ('health:idle:codex', 'codex idle with ready work for 45m')")
        db.commit()
        self.sup.upd('F002', last_build_result={'limitations': ['Replay not run in the sandbox']})
        self.sup.upd('F001', state='blocked', question='Answer with: answer F001 --text yes\n'
                     'Worker question: should kickoff use the 2025 rules? Recommendation: yes')
        report = {'coalitionName': 'com.test.sup', 'procName': 'Python', 'parentProc': 'launchd',
                  'exception': {'type': 'EXC_CRASH', 'signal': 'SIGABRT'}, 'captureTime': '2026-11-30 10:00'}
        (self.crash_dir / 'Python-1.ips').write_text('{"app_name":"Python"}\n' + json.dumps(report))
        (self.crash_dir / 'Other-1.ips').write_text('{}\n' + json.dumps(dict(report, coalitionName='com.other')))
        for f in self.crash_dir.iterdir():
            os.utime(f, (T - 60, T - 60))

    def test_each_source_parses_its_fixture(self):
        self.seed_operational_sources()
        intake.ensure_schema(self.sup.db)
        self.sup.db.execute("INSERT INTO directions(at,source,origin,digest,text,task_id) VALUES (?,?,?,?,?,?)",
                            (T, 'lab_export', 'phone.json', 'x', json.dumps({'notes': ['Menus are slow on phone']}), 'DIR-0001'))
        self.sup.db.commit()
        result = self.run_pass()
        self.assertEqual(result['errors'], [])
        season = self.one('playtest of abc1234')
        self.assertEqual((season['source'], season['severity']), ('harrison', 'high'))
        self.assertIn('https://github.com/owner/test/blob/', season['evidence'])
        self.assertIn('docs/FEEDBACK.md?plain=1#L3', season['evidence'])
        self.assertEqual(self.one('Colors')['severity'], 'low')
        self.assertFalse([r for r in self.rows() if 'Empty heading' in r['title']])
        kickoff = self.one('Kickoff animation skips')
        self.assertEqual((kickoff['source'], kickoff['severity']), ('playtest', 'high'))
        self.assertIn('apps/web/kickoff.ts', json.loads(kickoff['paths']))
        self.assertIn('build abc1234', kickoff['detail'])
        self.assertEqual(self.one('Crowd noise')['source'], 'playtest')
        self.assertEqual(self.one('Menus are slow')['evidence'], 'direction D1 (phone.json)')
        self.assertEqual(self.one('never punts')['source'], 'ai_playtest')
        run_game = self.one('Run game wins')
        self.assertEqual((run_game['source'], run_game['severity']), ('balance', 'critical'))
        self.assertEqual(self.one('Kickers')['severity'], 'medium')
        chrome = self.one('launched Chrome')
        self.assertEqual((chrome['source'], chrome['severity'], chrome['hint']), ('followup', 'high', 'F002'))
        self.assertEqual(self.one('Replay not run')['source'], 'limitation')
        lesson = self.one('Run unit tests')
        self.assertEqual((lesson['source'], lesson['evidence']), ('lesson', 'lesson #1 (F001, F002)'))
        self.assertFalse([r for r in self.rows() if r['title'] == 'One-off'])
        self.assertEqual(self.one('2025 rules')['source'], 'question')
        crash = self.rows(source='crash')
        self.assertEqual(len(crash), 1)
        self.assertEqual((crash[0]['severity'], crash[0]['evidence']), ('critical', 'crash report Python-1.ips'))
        health = self.rows(source='health')
        self.assertEqual([(h['key'], h['severity']) for h in health], [('health:idle:codex', 'high')])
        for row in self.rows():
            self.assertTrue(row['key'] and row['source'] and row['severity'] in feedback.SEVERITIES and row['evidence'])

    def test_duplicates_merge_across_sources_and_passes(self):
        (self.lab_dir / 'copy.json').write_text(json.dumps(LAB_EXPORT))
        self.run_pass()
        kickoff = self.one('Kickoff animation skips')
        self.assertEqual(kickoff['occurrences'], 2)
        self.run_pass(T + 60)
        self.assertEqual(self.one('Kickoff animation skips')['occurrences'], 2)
        self.commit({'docs/FEEDBACK.md': FEEDBACK_MD + '\n## Later\nUnrelated note.\n'})
        self.run_pass(T + 120)
        self.assertEqual(self.one('playtest of abc1234')['occurrences'], 1)
        self.assertEqual(len(self.rows(source='harrison')), 3)

    def test_harrison_ranks_first_and_is_never_dismissed(self):
        self.seed_operational_sources()
        self.run_pass()
        ranked = feedback.planner_items(self.sup.db, 50)
        sources = [i['source'] for i in ranked]
        first_other = next(n for n, s in enumerate(sources) if s not in feedback.HARRISON_SOURCES)
        self.assertTrue(all(s not in feedback.HARRISON_SOURCES for s in sources[first_other:]))
        self.assertLess(sources.index('harrison'), sources.index('crash'))
        colors = self.one('Colors')
        self.assertEqual((colors['severity'], colors['state']), ('low', 'proposed'))
        self.assertEqual(self.one('Rename a local')['state'], 'dismissed')
        self.assertTrue(self.one('Rename a local')['reason'].startswith('no action:'))
        self.assertIn('Top open feedback inbox items, Riley\'s first', feedback.planner_context(self.sup))
        self.assertEqual(json.loads(feedback.planner_context(self.sup).split(': ', 1)[1])[0]['source'], 'harrison')

    def test_maps_to_existing_task_or_new_proposal(self):
        self.seed_operational_sources()
        self.commit({'docs/FEEDBACK.md': FEEDBACK_MD + '\n## Docs\nPlease update docs/PRODUCT.md wording.\n'})
        self.sup.upd('F001', state='queued', question=None)
        self.run_pass()
        season = self.one('playtest of abc1234')
        self.assertEqual((season['state'], season['task_id']), ('attached', 'F001'))
        events = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE task_id='F001'")]
        self.assertTrue(any(m.startswith('feedback FB%d attached as evidence' % season['id']) for m in events))
        self.assertEqual((self.one('never punts')['state'], self.one('never punts')['task_id']), ('attached', 'F002'))
        self.assertEqual(self.one('launched Chrome')['task_id'], 'F002')
        self.assertEqual((self.one('Run game wins')['state'], self.one('Run game wins')['task_id']), ('proposed', None))
        self.assertEqual(self.one('Docs')['state'], 'waiting')
        crash = self.rows(source='crash')[0]
        self.assertEqual(crash['state'], 'proposed')
        self.assertIn(crash['hint'], crash['reason'])
        self.assertEqual(self.tasks_added(), [])
        self.sup.upd('F001', state='done')
        self.sup.upd('F002', state='done')
        self.run_pass(T + 60)
        season = self.one('playtest of abc1234')
        self.assertEqual((season['state'], season['task_id']), ('waiting', 'F001'))
        self.assertTrue(season['reason'].startswith(feedback.CONFIRM))
        self.assertEqual(self.one('never punts')['state'], 'resolved')
        self.run_pass(T + 120)
        self.assertEqual(self.one('playtest of abc1234')['state'], 'waiting')
        feedback.close_item(self.sup, season['id'], 'fixed in F001')
        self.assertEqual(self.one('playtest of abc1234')['state'], 'closed')

    def tasks_added(self):
        return [r[0] for r in self.sup.db.execute('SELECT id FROM tasks') if r[0] not in ('F001', 'F002')]

    def test_crash_routes_to_existing_diagnosis(self):
        self.seed_operational_sources()
        crash_sig = ops.signature('crash', 'test', 'Python', 'launchd', 'EXC_CRASH', 'SIGABRT')
        result = feedback.project_pass(self.sup, self.ops_cfg, T, {'DIAG-' + crash_sig: 'queued'})
        crash = self.rows(source='crash')[0]
        self.assertEqual((crash['state'], crash['task_id']), ('attached', 'DIAG-' + crash_sig))
        self.assertTrue(result['changes'])
        feedback.project_pass(self.sup, self.ops_cfg, T + 60, {'DIAG-' + crash_sig: 'done', 'FIX-' + crash_sig: 'done'})
        self.assertEqual(self.rows(source='crash')[0]['state'], 'resolved')

    def test_done_diagnosis_without_reviewed_outcome_keeps_crash_open(self):
        self.seed_operational_sources()
        sig = ops.signature('crash', 'test', 'Python', 'launchd', 'EXC_CRASH', 'SIGABRT')
        diag, fix = 'DIAG-' + sig, 'FIX-' + sig
        feedback.project_pass(self.sup, self.ops_cfg, T, {diag: 'queued'})
        feedback.project_pass(self.sup, self.ops_cfg, T + 60, {diag: 'done'})
        self.assertEqual((self.rows(source='crash')[0]['state'], self.rows(source='crash')[0]['task_id']), ('attached', diag))
        feedback.project_pass(self.sup, self.ops_cfg, T + 120, {diag: 'done', fix: 'queued'})
        self.assertEqual((self.rows(source='crash')[0]['state'], self.rows(source='crash')[0]['task_id']), ('attached', fix))
        feedback.project_pass(self.sup, self.ops_cfg, T + 180, {diag: 'done'}, outcomes={diag: {'status': 'none'}})
        self.assertEqual(self.rows(source='crash')[0]['state'], 'dismissed')

    def test_scenario_feedback_export_keeps_each_answer(self):
        export = {'schemaVersion': 1, 'kind': 'scenario-feedback', 'buildSha': 'f00dcafe', 'buildDirty': False,
                  'scenario': {'id': 'demo/fourth-down', 'phase': 'demo', 'title': 'Fourth down'},
                  'result': {'summary': 'Punted'},
                  'answers': [{'questionId': 'q1', 'prompt': 'Was the call clear?', 'answer': 'Mostly'},
                              {'questionId': 'q2', 'prompt': 'Anything broken?', 'answer': 'Advance button froze'},
                              {'questionId': 'q3', 'prompt': 'Rate it', 'answer': None}]}
        (self.lab_dir / 'session.json').write_text(json.dumps(export))
        self.run_pass()
        froze = self.one('Advance button froze')
        self.assertEqual(froze['source'], 'playtest')
        for text in ('Question q2: Anything broken?', 'buildSha f00dcafe', 'scenario demo/fourth-down'):
            self.assertIn(text, froze['detail'])
        self.assertIn('Question q1', self.one('Mostly')['detail'])
        self.assertEqual(len(self.rows(source='playtest')), 2)

    def test_exports_beyond_the_file_limit_are_read_on_later_passes(self):
        for n in range(3):
            (self.lab_dir / ('s%d.json' % n)).write_text(json.dumps({'notes': ['Distinct note %d' % n]}))
        with patch.object(feedback, 'MAX_FILES', 2):
            for n in range(3):
                self.run_pass(T + 60 * n)
        self.assertEqual(sorted(r['title'] for r in self.rows(source='playtest') if r['title'].startswith('Distinct')),
                         ['Distinct note 0', 'Distinct note 1', 'Distinct note 2'])

    def test_projects_without_a_planner_route_proposals_to_review(self):
        self.seed_operational_sources()
        self.assertEqual(feedback.proposal_route(self.sup, self.config, self.ops_cfg), 'diagnosis')
        self.assertEqual(feedback.proposal_route(self.sup, self.config, dict(self.ops_cfg, selfhost=None)), 'review')
        feedback.project_pass(self.sup, self.ops_cfg, T, {}, 'diagnosis')
        run_game = self.one('Run game wins')
        self.assertEqual(run_game['state'], 'proposed')

        class Live:
            queued = []

            def queue_diagnosis(self, task):
                self.queued.append(task)
                return True

        live = Live()
        queued, errors = feedback.queue_diagnoses(self.sup, dict(self.ops_cfg, max_new_diagnoses=1), self.root, {}, live)
        self.assertEqual(errors, [])
        self.assertEqual(queued, [live.queued[0]['id']])
        self.assertIn('Crowd noise', live.queued[0]['title'])
        diag = feedback.feedback_diagnosis('test', run_game['key'])
        feedback.project_pass(self.sup, self.ops_cfg, T + 60, {diag: 'queued'}, 'diagnosis')
        self.assertEqual((self.one('Run game wins')['state'], self.one('Run game wins')['task_id']), ('attached', diag))
        colors_diag = feedback.feedback_diagnosis('test', self.one('Colors')['key'])
        feedback.project_pass(self.sup, self.ops_cfg, T + 120, {diag: 'done', colors_diag: 'done'}, 'diagnosis',
                              {diag: {'status': 'none'}, colors_diag: {'status': 'none'}})
        self.assertEqual(self.one('Run game wins')['state'], 'dismissed')
        colors = self.one('Colors')
        self.assertEqual(colors['state'], 'waiting')
        self.assertTrue(colors['reason'].startswith(feedback.CONFIRM))

    def add_task(self, tid, owned=(), state='queued'):
        self.sup.db.execute('INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state) '
                            'VALUES (?,?,?,?,?,?,?,?)', (tid, 99, 'Task ' + tid, 'codex', '[]', json.dumps(list(owned)),
                                                         '["works"]', state))
        self.sup.db.commit()

    def test_other_projects_without_a_planner_queue_reviewed_proposal_tasks(self):
        self.seed_operational_sources()
        feedback.project_pass(self.sup, self.ops_cfg, T, {}, 'review')
        run_game, colors = self.one('Run game wins'), self.one('Colors')
        tid, colors_tid = (feedback.review_task_id('test', i['key']) for i in (run_game, colors))
        self.assertEqual((run_game['state'], colors['state']), ('proposed', 'proposed'))
        queued, errors = feedback.queue_reviews(self.sup, dict(self.ops_cfg, max_new_diagnoses=50, max_open_diagnoses=50))
        self.assertEqual(errors, [])
        self.assertTrue({tid, colors_tid} <= set(queued))
        task = self.sup.task(tid)
        self.assertEqual((task['state'], task['owned_paths']), ('queued', ['docs/feedback/%s.json' % tid]))
        self.assertIn('Run game wins', task['acceptance'][0])
        self.assertEqual(feedback.queue_reviews(self.sup, self.ops_cfg), ([], []))
        feedback.project_pass(self.sup, self.ops_cfg, T + 60, {}, 'review')
        self.assertEqual((self.one('Run game wins')['state'], self.one('Run game wins')['task_id']), ('attached', tid))
        self.sup.db.execute("UPDATE tasks SET state='done' WHERE id IN (?,?)", (tid, colors_tid))
        self.sup.db.commit()
        feedback.project_pass(self.sup, self.ops_cfg, T + 120, {}, 'review')
        self.assertEqual(self.one('Run game wins')['state'], 'attached')
        self.sup.set_setting('imported:' + tid, 'yes')
        self.sup.set_setting('imported:' + colors_tid, 'yes')
        self.add_task(tid + '-01')
        feedback.project_pass(self.sup, self.ops_cfg, T + 180, {}, 'review')
        self.assertEqual((self.one('Run game wins')['state'], self.one('Run game wins')['task_id']), ('attached', tid + '-01'))
        self.assertEqual(self.one('Colors')['state'], 'waiting')
        self.assertTrue(self.one('Colors')['reason'].startswith(feedback.CONFIRM))
        self.sup.db.execute("UPDATE tasks SET state='done' WHERE id=?", (tid + '-01',))
        self.sup.db.commit()
        feedback.project_pass(self.sup, self.ops_cfg, T + 240, {}, 'review')
        self.assertEqual((self.one('Run game wins')['state'], self.one('Run game wins')['task_id']), ('resolved', tid + '-01'))

    def test_reviewed_implementation_follows_every_replacement_before_closing(self):
        feedback.ensure_schema(self.sup.db)
        for source in ('balance', 'harrison'):
            with self.subTest(source=source):
                key = 'replacement-' + source
                feedback.record(self.sup.db, [feedback.signal(key, source, 'medium', key, '', 'fixture')], T)
                self.sup.db.commit()
                tid = feedback.review_task_id('test', key)
                self.add_task(tid, state='done')
                self.sup.set_setting('imported:' + tid, 'yes')
                implementation = tid + '-01'
                self.add_task(implementation)
                feedback.triage(self.sup, T, route='review')
                self.sup.db.commit()
                self.assertEqual(self.one(key)['task_id'], implementation)
                first, second, nested = ('REPLACE-' + source + suffix for suffix in ('-A', '-B', '-C'))
                self.add_task(first)
                self.add_task(second, state='blocked')
                self.add_task(nested, state='blocked')
                self.sup.operator_task('supersede', implementation, reason='Split implementation', by=[first, second])
                self.sup.operator_task('supersede', first, reason='Narrow implementation', by=[nested])
                for at in (T + 60, T + 120):
                    feedback.triage(self.sup, at, route='review')
                    self.sup.db.commit()
                    item = self.one(key)
                    self.assertEqual((item['state'], item['task_id']), ('attached', nested))
                    self.assertIn('FB%d' % item['id'], feedback.planner_context(self.sup))
                self.sup.upd(nested, state='done')
                feedback.triage(self.sup, T + 180, route='review')
                self.sup.db.commit()
                self.assertEqual((self.one(key)['state'], self.one(key)['task_id']), ('attached', second))
                self.sup.upd(second, state='done')
                feedback.triage(self.sup, T + 240, route='review')
                self.sup.db.commit()
                item = self.one(key)
                self.assertEqual(item['state'], 'waiting' if source == 'harrison' else 'resolved')
                if source == 'harrison':
                    self.assertTrue(item['reason'].startswith(feedback.CONFIRM))

    def test_reviewed_implementation_with_uncertain_replacements_stays_open(self):
        tid = 'FBR-0123456789'
        implementation = tid + '-01'
        for replacements in ([], ['MISSING'], [implementation]):
            with self.subTest(replacements=replacements):
                tasks = {tid: {'id': tid, 'state': 'done'},
                         implementation: {'id': implementation, 'state': 'superseded',
                                          'superseded_by': replacements}}
                state, task_id, reason = feedback.reviewed(tid, tasks, {tid: 'yes'})
                self.assertEqual(state, 'attached')
                self.assertIn(task_id, tasks)

    def test_feedback_attached_to_an_unrelated_fix_task_completes_with_it(self):
        self.sup.db.execute("UPDATE tasks SET state='done' WHERE id IN ('F001','F002')")
        self.add_task('FIX-0123456789', ['apps/web/', 'packages/engine/'])
        self.run_pass()
        self.assertEqual((self.one('Kickoff animation')['state'], self.one('never punts')['task_id']),
                         ('attached', 'FIX-0123456789'))
        self.sup.db.execute("UPDATE tasks SET state='done' WHERE id='FIX-0123456789'")
        self.sup.db.commit()
        self.run_pass(T + 60)
        kickoff, punts = self.one('Kickoff animation'), self.one('never punts')
        self.assertEqual((kickoff['state'], kickoff['task_id']), ('waiting', 'FIX-0123456789'))
        self.assertTrue(kickoff['reason'].startswith(feedback.CONFIRM))
        self.assertEqual((punts['state'], punts['task_id']), ('resolved', 'FIX-0123456789'))

    def test_cleared_live_sources_resolve(self):
        self.seed_operational_sources()
        self.run_pass()
        self.sup.db.execute("UPDATE followups SET state='closed'")
        self.sup.db.execute("DELETE FROM settings WHERE key LIKE 'health:%'")
        self.sup.db.commit()
        self.run_pass(T + 60)
        self.assertEqual(self.one('launched Chrome')['state'], 'resolved')
        self.assertEqual(self.rows(source='health')[0]['state'], 'resolved')
        self.assertEqual(self.one('Run game wins')['state'], 'proposed')

    def test_digest_section_and_inbox(self):
        self.seed_operational_sources()
        digests = self.sup.state_dir / 'digests'
        digests.mkdir(exist_ok=True)
        path = digests / 'digest-2027-01-15.md'
        path.write_text('# Autopilot digest\nWindow: %s to %s\n\n## Needs you\n- nothing\n\n## Release train\n- quiet\n'
                        % (core.iso(T - 86400), core.iso(T)))
        self.run_pass()
        self.assertEqual(feedback.annotate_digest(self.sup, '2027-01-15', T), str(path))
        text = path.read_text()
        section = text[text.index('## Feedback'):]
        self.assertIn('- New: ', section)
        self.assertIn('- Triaged: ', section)
        self.assertIn('- Open: ', section)
        self.assertIn('- Waiting on Riley: ', section)
        self.assertIn('2025 rules', section)
        self.assertIn('## Release train', text)
        self.assertIsNone(feedback.annotate_digest(self.sup, '2027-01-15', T))
        inbox = feedback.render_inbox(self.sup.db, 'Test', 'Riley')
        self.assertLess(inbox.index('## Waiting on Riley'), inbox.index('## Open'))
        self.assertLess(inbox.index('playtest of abc1234'), inbox.index('Run game wins'))
        self.assertEqual(inbox, feedback.render_inbox(self.sup.db, 'Test', 'Riley'))

    def test_watch_rows_put_harrison_first_cap_changes_and_report_errors_once(self):
        changes = [{'id': n, 'state': 'proposed', 'source': 'balance', 'task': None, 'reason': 'r', 'title': 'B%d' % n}
                   for n in range(1, 30)]
        changes.append({'id': 40, 'state': 'waiting', 'source': 'harrison', 'task': 'F001', 'reason': 'r', 'title': 'H'})
        rows = feedback.rows_for({'project': 'p', 'changes': changes, 'errors': ['old', 'new']}, ['old'], limit=5)
        self.assertTrue(rows[0][1].startswith('FB40 harrison'))
        self.assertEqual(rows[5], ('p', '25 more feedback triage changes', 'See the feedback inbox and digest'))
        self.assertEqual(rows[6:], [('p', 'Feedback source unreadable: new', 'Retry next pass')])
        self.seed_operational_sources()
        cfg = dict(self.ops_cfg, configs=[str(self.config), str(self.root / 'missing' / 'config.json')],
                   selfhost=str(self.root / 'other-selfhost.json'), max_new_diagnoses=0)
        first = feedback.locked_pass(cfg, self.root / 'home', T, publish=False)['rows']
        self.assertIn('harrison', first[0][1])
        self.assertEqual(sum(r[1].startswith('Feedback state unreadable') for r in first), 1)
        self.assertEqual(feedback.locked_pass(cfg, self.root / 'home', T + 60, publish=False)['rows'], [])

    def test_publish_skips_unchanged_and_protected_inbox(self):
        class Publisher:
            def __init__(self, protected, current):
                self.selfhost = type('Cfg', (), {'protected': protected})
                self.current = current
                self.published = []

            def fetch(self):
                pass

            def main_ref(self):
                return 'origin/main'

            def show(self, ref, path):
                return self.current

            def publish(self, path, head, title, body, build, appended):
                self.published.append((path, head, build('old'), appended('old', build('old'))))
                return 7, 'https://github.com/owner/test/pull/7'

        same = Publisher([], 'text\n')
        self.assertIsNone(feedback.publish_inbox(self.ops_cfg, self.root, str(self.config), 'text\n', 'docs/feedback-inbox.md', same))
        changed = Publisher([], 'old\n')
        self.assertEqual(feedback.publish_inbox(self.ops_cfg, self.root, str(self.config), 'new\n', 'docs/feedback-inbox.md',
                                                changed)[0], 7)
        self.assertEqual(changed.published, [('docs/feedback-inbox.md', 'ops/feedback-inbox', 'new\n', True)])
        with self.assertRaises(ops.OpsError):
            feedback.publish_inbox(self.ops_cfg, self.root, str(self.config), 'new\n', 'docs/feedback-inbox.md',
                                   Publisher(['docs/'], 'old\n'))


if __name__ == '__main__':
    unittest.main()
