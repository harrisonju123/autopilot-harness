from datetime import date, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'harness'))
import autopilot
import journal


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-journal-')
        self.root = Path(self.tmp.name)
        repo = self.root / 'repo'
        repo.mkdir()
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'unit', 'repo': str(repo), 'github_repo': 'owner/unit', 'base_branch': 'main',
            'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'), 'guard': '/bin/true',
            'providers': {'codex': {}, 'claude': {}}, 'checks': [], 'game_check': None,
            'billing': 'subscription-login-only', 'api_fallback': False,
        }))
        (self.root / 'tasks.json').write_text(json.dumps([
            {'id': 'T1', 'title': 'An implementation task', 'provider': 'codex', 'depends_on': [],
             'owned_paths': ['src/'], 'acceptance': ['A meaningful behavior works.']},
            {'id': 'T2', 'title': 'Another implementation task', 'provider': 'claude', 'depends_on': [],
             'owned_paths': ['other/'], 'acceptance': ['Another meaningful behavior works.']},
        ]))
        self.sup = autopilot.Supervisor(self.config)
        self.sup.init()
        self.at = datetime(2026, 11, 29, 12).timestamp()

    def tearDown(self):
        self.sup.close()
        self.tmp.cleanup()

    def daily(self):
        journal.queue_daily(self.sup, '2026-11-30')
        return self.sup.task('MEMORY-2026-11-29')

    def lesson(self, text, tid='T1'):
        self.sup.record_lessons(self.sup.task(tid), 'build', [text])
        self.sup.db.commit()
        return self.sup.db.execute('SELECT id FROM lessons WHERE text=?', (text,)).fetchone()[0]

    def receipt(self, **actions):
        return dict({'promote': [], 'retire': [], 'dedupe': [], 'close': []}, **actions)

    def write_candidate(self, task, memory='# Project memory\n', receipt=None):
        root = self.sup.cfg.repo
        data = journal.spec(self.sup, task)
        for path, text in [(data['paths'][0], memory), (data['paths'][1], json.dumps(receipt or self.receipt()))]:
            full = root / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(text)
        self.sup.upd(task['id'], build_worktree=str(root), base_sha='a' * 40)
        return self.sup.task(task['id'])

    def test_journal_is_deterministic_and_includes_state_categories_and_pr_links(self):
        self.sup.upd('T1', state='done', pr_url='https://github.com/owner/unit/pull/7')
        messages = [('T1', 'DONE: PR #7 merged aaaa (merge bbbb)'), ('T2', 'BLOCKED: choose a contract'),
                    ('T2', 'operator hold: inspect candidate (evidence kept)'), ('T2', 'escalated to codex after 3 rejected builds'),
                    (None, 'tick error: retained evidence'), ('T1', 'MEMORY promoted lesson 2: keep identity checks'),
                    ('T1', 'MEMORY retired lesson 3: removed file'),
                    ('T2', 'failure checks_failed: ordinary worker check failure')]
        self.sup.db.executemany('INSERT INTO events(at,task_id,message) VALUES (?,?,?)',
                                [(self.at, tid, text) for tid, text in messages])
        self.sup.db.commit()
        expected = '\n'.join([
            '# Development journal 2026-11-29', '', '## Merges',
            '- T1: An implementation task https://github.com/owner/unit/pull/7', '', '## Blocks',
            '- T2: BLOCKED: choose a contract', '', '## Operator decisions',
            '- T2: operator hold: inspect candidate (evidence kept)', '', '## Escalations',
            '- T2: escalated to codex after 3 rejected builds', '', '## Harness incidents',
            '- tick error: retained evidence', '', '## Lessons promoted or retired',
            '- T1: MEMORY promoted lesson 2: keep identity checks', '- T1: MEMORY retired lesson 3: removed file', ''])
        data = journal.snapshot(self.sup, '2026-11-29')
        self.assertEqual(len(data['events']), len(messages) - 1)
        self.assertEqual(journal.render(data), expected)
        self.sup.event(None, 'tick error: later day')
        self.assertEqual(journal.render(journal.snapshot(self.sup, '2026-11-29')), expected)
        self.assertEqual(journal.render(data), expected)

    def test_daily_task_uses_normal_build_review_checks_and_pr_integration(self):
        task = self.daily()
        self.daily()
        self.assertEqual(len(self.sup.tasks()), 3)
        self.assertNotEqual(self.sup.reviewer_for(task), task['provider'])
        self.assertEqual(task['owned_paths'], ['docs/MEMORY.md', 'docs/memory/2026-11-29.json', 'docs/journal/2026-11-29.md'])
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build') as build:
            self.sup.upd('T1', state='done')
            self.sup.upd('T2', state='done')
            self.sup.dispatch()
        self.assertEqual(build.call_args.args[0]['id'], task['id'])
        root = self.sup.cfg.repo
        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit')
        git('config', 'user.email', 'unit@example.invalid')
        git('commit', '-q', '--allow-empty', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        task = self.write_candidate(task)
        self.sup.upd(task['id'], base_sha=base, state='building', attempt=1)
        task = self.sup.task(task['id'])
        jd = self.root / 'job'
        jd.mkdir()
        with patch.object(self.sup, 'run_checks', return_value=(True, [])) as checks:
            ok, kind, detail, candidate = self.sup.validate_and_commit(task, jd, 1)
        self.assertTrue(ok, (kind, detail))
        self.assertEqual(checks.call_args.args[1], 'validate')
        self.assertEqual(git('show', 'HEAD:docs/journal/2026-11-29.md'), journal.render(journal.spec(self.sup, task)['snapshot']).strip())
        sha = candidate['sha']
        self.sup.upd(task['id'], candidate_sha=sha, approved_sha=sha, reviewed_sha=sha, state='integrating')
        view = {'state': 'MERGED', 'headRefOid': sha, 'mergeCommit': {'oid': sha}, 'baseRefName': 'main',
                'url': 'https://github.com/owner/unit/pull/8'}
        with patch.object(self.sup, 'gh', return_value=(0, json.dumps(view), '')), \
                patch.object(self.sup, 'fetch'), patch.object(self.sup, 'is_ancestor', return_value=True), \
                patch.object(self.sup, 'guard_finish'):
            self.sup.verify_and_done(self.sup.task(task['id']), {'number': 8})
        journal.apply_completed(self.sup)
        self.assertEqual(self.sup.task(task['id'])['state'], 'done')
        self.assertEqual(self.sup.setting('curated:' + task['id']), 'yes')
        self.assertIsNone(self.sup.setting('curation_error:' + task['id']))

    def test_memory_bound_rejects_oversize_and_keeps_raw_lessons(self):
        task = self.daily()
        self.sup.cfg.memory_max_lines = 3
        data = journal.spec(self.sup, task)
        data['max_lines'] = 3
        self.sup.set_setting('daily:' + task['id'], json.dumps(data))
        raw = self.lesson('Retain useful raw evidence across all curation runs.')
        for memory in ('one\ntwo\nthree\nfour\n', 'x' * 1001):
            with self.subTest(memory=memory[:20]), self.assertRaisesRegex(ValueError, 'bound'):
                journal.validate(self.sup, task, memory, self.receipt(), self.sup.cfg.repo)
        journal.validate(self.sup, task, 'one\ntwo\nthree\n', self.receipt(), self.sup.cfg.repo)
        self.assertEqual(self.sup.db.execute('SELECT id FROM lessons').fetchone()[0], raw)

    def test_failed_daily_dependencies_do_not_stall_later_days_or_discard_evidence(self):
        first = self.daily()
        self.sup.upd(first['id'], candidate_sha='a' * 40, build_worktree='retained-first-tree')
        journal.queue_daily(self.sup, '2026-12-01')
        second_id = 'MEMORY-2026-11-30'
        self.assertEqual(self.sup.task(second_id)['depends_on'], [first['id']])
        self.sup.upd(first['id'], state='superseded', superseded_by=[])
        journal.queue_daily(self.sup, '2026-12-02')
        third_id = 'MEMORY-2026-12-01'
        self.assertEqual(self.sup.task(third_id)['depends_on'], [second_id])
        self.sup.close()
        self.sup.open_db()
        self.sup.upd('T1', state='done')
        self.sup.upd('T2', state='done')
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build') as build:
            self.sup.dispatch()
        self.assertEqual(build.call_args.args[0]['id'], second_id)
        self.assertTrue(self.sup.deps_done(self.sup.task(second_id)))
        self.sup.operator_task('block', second_id, 'Unusable curation result', [])
        journal.queue_daily(self.sup, '2026-12-03')
        self.assertEqual(self.sup.task('MEMORY-2026-12-02')['depends_on'], [third_id])
        journal.refresh_dependencies(self.sup)
        self.assertTrue(self.sup.deps_done(self.sup.task(third_id)))
        self.assertEqual(self.sup.task(first['id'])['candidate_sha'], 'a' * 40)
        self.assertEqual(self.sup.task(first['id'])['build_worktree'], 'retained-first-tree')
        self.assertIsNotNone(journal.spec(self.sup, self.sup.task(first['id'])))

    def test_daily_dependency_repair_keeps_holds_replacements_and_ordinary_gates(self):
        first = self.daily()
        self.sup.operator_task('hold', first['id'], 'Inspect candidate', [])
        journal.queue_daily(self.sup, '2026-12-01')
        next_id = 'MEMORY-2026-11-30'
        journal.refresh_dependencies(self.sup)
        self.assertFalse(self.sup.deps_done(self.sup.task(next_id)))
        self.sup.operator_task('supersede', first['id'], 'Use explicit replacement', ['T1'])
        journal.refresh_dependencies(self.sup)
        self.assertEqual(self.sup.task(next_id)['depends_on'], [first['id']])
        self.assertFalse(self.sup.deps_done(self.sup.task(next_id)))
        self.sup.upd('T1', state='done')
        self.assertTrue(self.sup.deps_done(self.sup.task(next_id)))
        self.sup.upd('T2', owned_paths=['docs/MEMORY.md'], state='blocked')
        journal.queue_daily(self.sup, '2026-12-02')
        journal.refresh_dependencies(self.sup)
        self.assertIn('T2', self.sup.task('MEMORY-2026-12-01')['depends_on'])
        self.sup.upd('T1', state='queued', depends_on=[first['id']])
        self.sup.upd(first['id'], superseded_by=[])
        journal.refresh_dependencies(self.sup)
        self.assertEqual(self.sup.task('T1')['depends_on'], [first['id']])
        self.assertFalse(self.sup.deps_done(self.sup.task('T1')))

    def test_curation_evidence_and_prompt_size_stay_bounded_as_history_grows(self):
        for i in range(584):
            text = 'Durable rule %d: ' % i + 'x' * 370
            last_lesson = self.lesson(text)
            self.lesson(text, 'T2')
        self.sup.db.executemany('INSERT INTO followups(at,task_id,file,detail) VALUES (?,?,?,?)',
                                [(self.at, 'T1', 'src/worker.py', 'Follow-up %d: ' % i + 'f' * 1900) for i in range(397)])
        self.sup.db.executemany(
            'INSERT INTO tasks(id,ord,title,state,updated_at,merged_sha,pr_url,acceptance,owned_paths) VALUES (?,?,?,?,?,?,?,?,?)',
            [('DONE-%d' % i, i + 10, 'Merged task %d' % i, 'done', self.at,
              'b' * 40, 'https://github.com/owner/unit/pull/%d' % (i + 1),
              json.dumps(['Large acceptance ' + 'a' * 10000]), json.dumps(['src/'])) for i in range(72)])
        self.sup.db.commit()
        task = self.daily()
        task.update(base_sha='a' * 40, candidate_sha='b' * 40, build_worktree=str(self.sup.cfg.repo))
        receipt = self.receipt(retire=[{'id': last_lesson}], close=[{'id': 397, 'resolved_by': 'DONE-0'}])
        def fake_git(repo, *args, **kwargs):
            if args[0] == 'show' and args[-1].endswith('.json'):
                return 0, json.dumps(receipt), ''
            return (0, '', '') if kwargs.get('check') is False else ''
        with patch.object(self.sup, 'git', side_effect=fake_git):
            evidence = journal.curation_context(self.sup, task)
            self.assertEqual(evidence, journal.curation_context(self.sup, task))
            payload = json.loads(evidence[-1])
            self.assertLessEqual(len(evidence[-1]), journal.EVIDENCE_LIMIT)
            for section in payload.values():
                self.assertGreater(section['omitted'], 0)
            self.assertEqual(payload['lessons']['items'][0]['id'], last_lesson)
            self.assertEqual(payload['lessons']['items'][0]['task_count'], 2)
            self.assertEqual(payload['followups']['items'][0]['id'], 397)
            self.assertEqual(payload['merged_last_30_days_or_receipt']['items'][0]['id'], 'DONE-0')
            for prompt in (self.sup.build_prompt(task), self.sup.review_prompt(task, 'claude', self.sup.cfg.repo)):
                self.assertLess(len(prompt), 65000)
                self.assertNotIn('Large acceptance', prompt)
                self.assertIn('omitted', prompt)
            task['candidate_sha'] = None
            first_samples = json.loads(journal.curation_context(self.sup, task)[-1])
            self.sup.close()
            self.sup.open_db()
            journal.queue_daily(self.sup, '2026-12-01')
            next_samples = json.loads(journal.curation_context(self.sup, self.sup.task('MEMORY-2026-11-30'))[-1])
            for kind in first_samples:
                first_ids = {row['id'] for row in first_samples[kind]['items']}
                next_ids = {row['id'] for row in next_samples[kind]['items']}
                self.assertGreaterEqual(len(next_ids - first_ids), len(first_ids) // 2)
            self.assertIn(last_lesson, {row['id'] for row in next_samples['lessons']['items']})
        data = journal.spec(self.sup, task)
        data['snapshot']['events'] = [{'task_id': 'T1', 'message': 'tick error: ' + 'x' * 60000}]
        self.sup.set_setting('daily:' + task['id'], json.dumps(data))
        task['candidate_sha'] = 'b' * 40
        with patch.object(self.sup, 'git', return_value=(0, 'x' * 100000, '')):
            evidence = journal.curation_context(self.sup, task)
        self.assertLess(len('\n'.join(evidence)), 61000)
        self.assertEqual('\n'.join(evidence).count('[truncated;'), 2)

    def test_curation_cursors_cover_backlog_and_new_arrivals_without_changing_old_samples(self):
        initial = {self.lesson('Backlog rule %d: ' % i + 'x' * 360) for i in range(100)}
        covered = set()
        first = None
        for offset in range(8):
            newest = self.lesson('New arrival %d: ' % offset + 'n' * 360)
            today = (date(2026, 11, 30) + timedelta(days=offset)).isoformat()
            journal.queue_daily(self.sup, today)
            tid = 'MEMORY-' + (date.fromisoformat(today) - timedelta(days=1)).isoformat()
            task = self.sup.task(tid)
            selected = journal.spec(self.sup, task)['samples']['lessons']
            self.assertIn(newest, selected)
            covered.update(selected)
            if first is None:
                first = (task, list(selected))
            self.assertEqual(journal.spec(self.sup, first[0])['samples']['lessons'], first[1])
        self.assertLessEqual(initial, covered)

    def test_daily_marker_does_not_parse_completed_or_waiting_snapshots(self):
        first = self.daily()
        self.sup.upd(first['id'], state='blocked')
        journal.queue_daily(self.sup, '2026-12-01')
        self.sup.upd(first['id'], state='done')
        self.sup.set_setting('curated:' + first['id'], 'yes')
        with patch.object(journal, 'spec', side_effect=AssertionError('snapshot parsed on scheduler path')):
            self.assertTrue(journal.is_daily(self.sup, first))
            self.assertFalse(journal.is_daily(self.sup, self.sup.task('T1')))
            journal.refresh_dependencies(self.sup)
            journal.apply_completed(self.sup)

    def test_failed_queue_does_not_advance_curation_cursors(self):
        for i in range(30):
            self.lesson('A durable queue rule %d: ' % i + 'x' * 360)
        sample = journal.sample_rows
        def interrupted(sup, kind, rows):
            if kind == 'followups':
                raise RuntimeError('queue interrupted')
            return sample(sup, kind, rows)
        with patch.object(journal, 'sample_rows', side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, 'queue interrupted'):
                self.daily()
        self.assertIsNone(self.sup.task('MEMORY-2026-11-29'))
        self.assertIsNone(self.sup.setting('curation_cursor:lessons'))
        self.assertIn(1, journal.spec(self.sup, self.daily())['samples']['lessons'])

    def test_bare_filename_retirement_defers_when_that_file_exists_under_another_directory(self):
        lesson = self.lesson('autopilot.py requires verified ownership before dispatch.')
        task = self.daily()
        file = self.sup.cfg.repo / 'harness/autopilot.py'
        file.parent.mkdir()
        file.write_text('def dispatch():\n    pass\n')
        receipt = self.receipt(retire=[{'id': lesson, 'file': 'autopilot.py', 'symbol': '', 'reason': 'Removed file.'}])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)
        with patch.object(self.sup, 'git', side_effect=[(0, '', ''), (0, 'harness/autopilot.py\n', '')]):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo, ref='a' * 40)
        file.unlink()
        journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)

    def test_retirement_requires_whole_file_and_symbol_references(self):
        lesson = self.lesson('data.py requires old_identity_check before dispatch.')
        task = self.daily()
        for file, symbol in [('a.py', ''), ('data.py', 'identity_check')]:
            with self.subTest(file=file, symbol=symbol):
                if symbol:
                    (self.sup.cfg.repo / file).write_text('def replacement():\n    pass\n')
                receipt = self.receipt(retire=[{'id': lesson, 'file': file, 'symbol': symbol, 'reason': 'Removed reference.'}])
                with self.assertRaisesRegex(ValueError, 'reference'):
                    journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)

    def test_dedupe_rejects_inactive_targets_from_previous_receipts(self):
        lesson = self.lesson('Always verify process ownership before releasing workers.')
        target = self.lesson('Verify worker ownership before release.')
        task = self.daily()
        for state in ('retired', 'duplicate'):
            with self.subTest(state=state):
                self.sup.db.execute('INSERT OR REPLACE INTO lesson_curation VALUES (?,?,?,?,?)',
                                    (target, state, None, 'Previous receipt.', 'MEMORY-earlier'))
                receipt = self.receipt(dedupe=[{'id': lesson, 'into': target, 'reason': 'Same ownership rule.'}])
                with self.assertRaisesRegex(ValueError, 'remain active'):
                    journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)

    def test_retirement_of_missing_file_is_applied_only_after_merge_and_logged_once(self):
        lesson = self.lesson('Keep src/removed.py identity checks before releasing workers.')
        task = self.daily()
        receipt = self.receipt(retire=[{'id': lesson, 'file': 'src/removed.py', 'symbol': '', 'reason': 'Referenced file was removed.'}])
        journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)
        files = {'docs/MEMORY.md': '# Memory\n', journal.spec(self.sup, task)['paths'][1]: json.dumps(receipt),
                 journal.spec(self.sup, task)['paths'][2]: journal.render(journal.spec(self.sup, task)['snapshot'])}
        def fake_git(repo, *args, **kwargs):
            if args[0] == 'ls-tree':
                return 0, '', ''
            return 0, files.get(args[-1].split(':', 1)[-1], ''), ''
        with patch.object(self.sup, 'git', side_effect=fake_git):
            journal.apply_completed(self.sup)
            self.assertIsNone(self.sup.db.execute('SELECT * FROM lesson_curation').fetchone())
            self.sup.upd(task['id'], state='done', candidate_sha='a' * 40, approved_sha='a' * 40,
                         reviewed_sha='a' * 40, merged_sha='b' * 40, pr_url='https://github.com/owner/unit/pull/8')
            journal.apply_completed(self.sup)
            journal.apply_completed(self.sup)
        self.assertEqual(self.sup.db.execute('SELECT state FROM lesson_curation').fetchone()[0], 'retired')
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM lessons').fetchone()[0], 1)
        self.assertNotIn('src/removed.py', '\n'.join(self.sup.relevant_lessons(self.sup.task('T1'))))
        self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'MEMORY retired%'").fetchone()[0], 1)
        counts = self.sup.status_data()['memory']
        self.assertEqual((counts['lessons']['raw'], counts['lessons']['retired']), (1, 1))

    def test_existing_file_and_symbol_prevent_retirement_and_symlinks_fail_closed(self):
        lesson = self.lesson('src/active.py requires identity_check for process ownership.')
        task = self.daily()
        file = self.sup.cfg.repo / 'src/active.py'
        file.parent.mkdir()
        file.write_text('def identity_check():\n    pass\n')
        receipt = self.receipt(retire=[{'id': lesson, 'file': 'src/active.py', 'symbol': 'identity_check', 'reason': 'Symbol removed.'}])
        with self.assertRaisesRegex(ValueError, 'still exists'):
            journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)
        file.write_text('def replacement():\n    pass\n')
        journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)
        file.unlink()
        file.symlink_to(self.root / 'missing')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            journal.validate(self.sup, task, '# Memory\n', receipt, self.sup.cfg.repo)

    def test_recurrence_deduplication_and_later_merge_followup_closure(self):
        lesson = self.lesson('Verify process start identities before releasing command launchers.')
        self.lesson('Verify process start identities before releasing command launchers.', 'T2')
        duplicate = self.lesson('Verify the command launcher process identity before release.', 'T2')
        self.sup.db.execute('INSERT INTO followups(at,task_id,severity,file,detail) VALUES (?,?,?,?,?)',
                            (self.at, 'T1', 'minor', 'src/process.py', 'Launcher still needs a verified identity.'))
        fid = self.sup.db.execute('SELECT id FROM followups').fetchone()[0]
        self.sup.upd('T2', state='done', merged_sha='b' * 40, pr_url='https://github.com/owner/unit/pull/9')
        self.sup.db.execute('INSERT INTO events(at,task_id,message) VALUES (?,?,?)', (self.at + 10, 'T2', 'DONE: PR #9 merged'))
        self.sup.db.commit()
        task = self.daily()
        text = 'Verify process start identities before releasing command launchers.'
        receipt = self.receipt(promote=[{'id': lesson, 'text': text, 'related': []}],
                               dedupe=[{'id': duplicate, 'into': lesson, 'reason': 'Equivalent identity rule.'}],
                               close=[{'id': fid, 'resolved_by': 'T2', 'reason': 'Merged launcher verifies start identity.'}])
        journal.validate(self.sup, task, '# Memory\n- ' + text + '\n', receipt, self.sup.cfg.repo)
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM lesson_occurrences WHERE lesson_id=?', (lesson,)).fetchone()[0], 2)
        data = journal.spec(self.sup, task)
        files = {journal.MEMORY: '# Memory\n- ' + text + '\n', data['paths'][1]: json.dumps(receipt),
                 data['paths'][2]: journal.render(data['snapshot'])}
        self.sup.upd(task['id'], state='done', candidate_sha='a' * 40, approved_sha='a' * 40,
                     reviewed_sha='a' * 40, merged_sha='b' * 40, pr_url='https://github.com/owner/unit/pull/10')
        with patch.object(self.sup, 'git', side_effect=lambda repo, *args, **kw: (0, files[args[-1].split(':', 1)[-1]], '')):
            journal.apply_completed(self.sup)
        self.assertEqual(self.sup.db.execute('SELECT state FROM followups WHERE id=?', (fid,)).fetchone()[0], 'closed')
        self.assertEqual(dict(self.sup.db.execute('SELECT lesson_id,state FROM lesson_curation')), {lesson: 'promoted', duplicate: 'duplicate'})
        self.assertEqual(journal.counts(self.sup)['lessons']['raw'], 2)
        with self.assertRaisesRegex(ValueError, 'later verified'):
            journal.validate(self.sup, task, '- ' + text, self.receipt(close=[{'id': fid, 'resolved_by': 'T2', 'reason': 'Already closed.'}]), self.sup.cfg.repo)
        with self.assertRaisesRegex(ValueError, 'existing promotion removed'):
            journal.validate(self.sup, task, '# Empty memory', self.receipt(), self.sup.cfg.repo)
        with self.assertRaisesRegex(ValueError, 'later verified'):
            journal.validate(self.sup, task, '- ' + text, self.receipt(close=[{'id': fid, 'resolved_by': 'T1', 'reason': 'No merge.'}]), self.sup.cfg.repo)
        with self.assertRaisesRegex(ValueError, 'recurrence'):
            journal.validate(self.sup, task, '- Task trivia', self.receipt(promote=[{'id': duplicate, 'text': 'Task trivia', 'related': []}]), self.sup.cfg.repo)

    def test_memory_precedes_capped_relevant_raw_lessons_in_both_prompts(self):
        self.lesson('A raw unrelated lesson with a source-specific constraint.', 'T2')
        for i in range(24):
            self.lesson('Related durable rule number %s for worker identity.' % i)
        promoted = self.lesson('A promoted rule must not be repeated among raw hints.')
        self.sup.db.execute('INSERT INTO lesson_curation VALUES (?,?,?,?,?)',
                            (promoted, 'promoted', None, 'Curated identity rule.', 'MEMORY-earlier'))
        self.sup.db.commit()
        task = self.sup.task('T1')
        task.update(base_sha='a' * 40, candidate_sha='b' * 40, build_worktree=str(self.sup.cfg.repo))
        with patch.object(self.sup, 'git', side_effect=lambda repo, *args, **kw: (0, '# Memory\n- Curated identity rule.', '') if kw.get('check') is False else ''):
            for prompt in (self.sup.build_prompt(task), self.sup.review_prompt(task, 'claude', self.sup.cfg.repo)):
                self.assertLess(prompt.index('Curated identity rule'), prompt.index('Project lessons from earlier jobs'))
                self.assertNotIn('Related durable rule number 0 ', prompt)
                self.assertIn('Related durable rule number 23 ', prompt)
                self.assertNotIn('A promoted rule must not be repeated', prompt)
        self.assertEqual(len(self.sup.relevant_lessons(task)), 16)

    def test_journal_optout_custom_path_notes_and_daily_backlog(self):
        self.sup.cfg.journal_path = 'history/development'
        task = self.write_candidate(self.daily())
        path = self.sup.cfg.repo / 'history/development/2026-11-29.md'
        path.parent.mkdir(parents=True)
        path.write_text('discard generated changes\n## Notes\nOperator observation.\n')
        with patch.object(self.sup, 'git', return_value=(128, '', 'missing')):
            journal.prepare(self.sup, task)
        self.assertTrue(path.read_text().startswith('# Development journal 2026-11-29\n'))
        self.assertIn('## Notes\nOperator observation.', path.read_text())
        self.sup.cfg.journal_path = False
        journal.queue_daily(self.sup, '2026-12-01')
        next_task = self.sup.task('MEMORY-2026-11-30')
        self.assertEqual(next_task['depends_on'], [task['id']])
        self.assertEqual(next_task['owned_paths'], ['docs/MEMORY.md', 'docs/memory/2026-11-30.json'])

    def test_unreadable_merged_receipt_preserves_raw_state_and_retries_only_that_task(self):
        task = self.daily()
        self.sup.upd(task['id'], state='done', candidate_sha='a' * 40, approved_sha='a' * 40,
                     reviewed_sha='a' * 40, merged_sha='b' * 40, pr_url='https://github.com/owner/unit/pull/8')
        data = journal.spec(self.sup, task)
        with patch.object(self.sup, 'git', return_value=(128, '', 'temporarily unavailable')):
            journal.apply_completed(self.sup)
        self.assertIsNotNone(self.sup.setting('curation_error:' + task['id']))
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertIsNone(self.sup.db.execute('SELECT * FROM lesson_curation').fetchone())
        self.sup.set_setting('curation_retry:' + task['id'], '0')
        files = {journal.MEMORY: '# Memory\n', data['paths'][1]: json.dumps(self.receipt()), data['paths'][2]: journal.render(data['snapshot'])}
        with patch.object(self.sup, 'git', side_effect=lambda repo, *args, **kw: (0, files[args[-1].split(':', 1)[-1]], '')):
            journal.apply_completed(self.sup)
        self.assertEqual(self.sup.setting('curated:' + task['id']), 'yes')
        self.assertIsNone(self.sup.setting('curation_error:' + task['id']))

    def test_existing_database_migrates_without_losing_lessons(self):
        lesson = self.lesson('Preserve lessons while migrating the existing SQLite database.')
        self.sup.db.executescript('DROP TABLE lesson_occurrences; DROP TABLE lesson_curation;')
        self.sup.close()
        self.sup.open_db()
        self.assertEqual(self.sup.db.execute('SELECT lesson_id FROM lesson_occurrences').fetchone()[0], lesson)
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM lessons').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
