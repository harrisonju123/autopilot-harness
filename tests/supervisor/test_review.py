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


class ReviewTests(SupervisorCase):
    def split_plan(self, count=2):
        self.sup.upd('T1', candidate_sha='a' * 40, base_sha='b' * 40)
        self.sup.upd('T2', owned_paths=['other/'])
        with self.sup.tx(immediate=True):
            self.sup.queue_split(self.sup.task('T1'))
        parts = [{'id': 'SPLIT-T1-%02d' % i, 'title': 'Implement split part %d' % i, 'provider': 'codex',
                  'depends_on': [], 'owned_paths': ['src/part%d.py' % i],
                  'acceptance': ['The split part implements its remaining criteria.']}
                 for i in range(1, count + 1)]
        return self.sup.task('SPLIT-T1'), {'tasks': parts}

    def test_split_sibling_dependencies_survive_import_and_gate_dispatch_until_done(self):
        task, plan = self.split_plan()
        first, second = plan['tasks']
        second['depends_on'] = [first['id']]
        plan['tasks'].reverse()
        changed = [part['owned_paths'][0] for part in plan['tasks']]
        self.assertEqual(self.sup.validate_split(task, plan, self.sup.tasks(), changed), plan['tasks'])
        prompt = ' '.join(task['acceptance'])
        self.assertIn("types, contracts or data", prompt)
        self.assertIn('keep independent parts independent with depends_on: []', prompt)
        self.sup.upd(task['id'], state='done', candidate_sha='c' * 40, reviewed_sha='c' * 40, approved_sha='c' * 40)
        with patch.object(self.sup, 'fetch', return_value='d' * 40), \
                patch.object(self.sup, 'git', return_value=json.dumps(plan)), \
                patch.object(self.sup, 'split_changed_paths', return_value=changed):
            self.sup.import_split_plans()
            self.sup.import_split_plans()
        self.assertEqual(self.sup.setting('imported:' + task['id']), 'yes')
        self.assertEqual(self.sup.task(first['id'])['depends_on'], [])
        self.assertEqual(self.sup.task(second['id'])['depends_on'], [first['id']])
        for part in plan['tasks']:
            self.assertEqual(self.sup.task(part['id'])['candidate_dependency'],
                             {'task': 'T1', 'sha': 'a' * 40, 'base': 'b' * 40})
        launched = []

        def launch(part):
            launched.append(part['id'])
            self.sup.upd(part['id'], state='building')

        with patch.object(self.sup, 'playtest_feedback_text', return_value=''), \
                patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build', side_effect=launch):
            self.sup.dispatch()
            self.assertEqual(launched, [first['id']])
            for state in ('building', 'blocked', 'approved'):
                self.sup.upd(first['id'], state=state)
                self.sup.dispatch()
                self.assertEqual(launched, [first['id']])
            self.sup.upd(first['id'], state='done')
            self.sup.dispatch()
            self.assertEqual(launched, [first['id'], second['id']])
        self.assertFalse(self.sup.deps_done(self.sup.task('T2')))
        self.sup.upd(second['id'], state='done')
        self.assertTrue(self.sup.deps_done(self.sup.task('T2')))

    def test_split_dependencies_reject_original_plan_and_non_sibling_ids(self):
        task, plan = self.split_plan()
        for dependency in ('T1', 'SPLIT-T1', 'T2', 'UNKNOWN', 'SPLIT-T1-03'):
            with self.subTest(dependency=dependency):
                plan['tasks'][1]['depends_on'] = [dependency]
                with self.assertRaisesRegex(ValueError, 'only sibling tasks in this plan'):
                    self.sup.validate_split(task, plan, self.sup.tasks(), [])
        for dependencies in (None, 'SPLIT-T1-01', {}, [None], [{}], [1]):
            with self.subTest(dependencies=dependencies):
                plan['tasks'][1]['depends_on'] = dependencies
                with self.assertRaisesRegex(ValueError, 'list of sibling task ids'):
                    self.sup.validate_split(task, plan, self.sup.tasks(), [])

    def test_split_dependencies_reject_self_and_transitive_cycles(self):
        task, plan = self.split_plan(count=4)
        for length in range(1, 5):
            with self.subTest(length=length):
                for i, part in enumerate(plan['tasks']):
                    part['depends_on'] = [plan['tasks'][(i + 1) % length]['id']] if i < length else []
                with self.assertRaisesRegex(ValueError, 'split dependency cycle'):
                    self.sup.validate_split(task, plan, self.sup.tasks(), [])

    def test_review_prompt_reserves_failed_checks_for_revise(self):
        sha, base = 'c' * 40, 'b' * 40
        self.sup.upd('T1', base_sha=base, candidate_sha=sha, last_build_result={}, check_evidence=[])
        with patch.object(self.sup, 'git', return_value=''):
            prompt = self.sup.review_prompt(self.sup.task('T1'), 'claude', str(self.work))
        self.assertIn('never approve with a failed check', prompt)

    def test_review_prompt_allows_ignored_build_output(self):
        sha, base = 'c' * 40, 'b' * 40
        self.sup.upd('T1', base_sha=base, candidate_sha=sha, last_build_result={}, check_evidence=[])
        with patch.object(self.sup, 'git', return_value=''):
            prompt = self.sup.review_prompt(self.sup.task('T1'), 'claude', str(self.work))
        self.assertIn('do not rerun the full suite', prompt)
        self.assertIn('run focused tests', prompt)
        self.assertIn('Gitignored build output', prompt)

    def test_review_prompt_binds_passing_validate_result_to_candidate_tree(self):
        git, base, job = self.candidate_repo()
        with patch.object(self.sup, 'spawn_check', return_value=123):
            cid = self.sup.start_check(self.sup.task('T1'), 'validate', 'job:%d' % job['id'], str(self.work), [])
        self.sup.check_upd(cid, state='finished', finished_at=runner.now(), outcome={'ok': True, 'evidence': []})
        self.sup.close_check(self.sup.check_row(cid), 'consumed')
        git('add', '-A')
        git('commit', '-qm', 'candidate')
        candidate = git('rev-parse', 'HEAD')
        self.sup.upd('T1', candidate_sha=candidate, last_build_result={})
        task = self.sup.task('T1')
        prompt = self.sup.review_prompt(task, 'claude', str(self.work))
        self.assertIn('"candidate_sha": "' + candidate + '"', prompt)
        self.assertIn('"check_id": %d' % cid, prompt)
        self.assertIn('"tree_id": "' + git('rev-parse', 'HEAD^{tree}') + '"', prompt)
        self.assertIn('"ok": true', prompt)
        task['candidate_sha'] = base
        self.assertIsNone(self.sup.candidate_check_result(task, str(self.work))['recorded_tree_result'])

    def test_review_lessons_reach_related_prompts_and_minor_findings_become_followups(self):
        job, directory = self.job(kind='review')
        sha = 'a' * 40
        review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'Review', 'checks': [],
                  'findings': [{'severity': 'minor', 'file': 'src/file.py', 'detail': 'Speeds have no upper bound'}],
                  'lessons': ['The coaches endpoint needs a team or coach id, not only a year']}
        runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
        with patch.object(self.sup, 'git', return_value=sha), patch.object(self.sup, 'tree_status', return_value=''),\
                patch.object(self.sup, 'guard_finish'):
            self.sup.finish_review(job, self.sup.task('T1'), {'kind': 'ok', 'result': review}, directory)
        self.assertEqual(self.sup.task('T1')['state'], 'approved')
        self.assertIn('coaches endpoint needs a team', self.sup.build_prompt(self.sup.task('T2')))
        self.assertEqual([f['detail'] for f in self.sup.open_followups()], ['Speeds have no upper bound'])

    def test_operator_mac_frame_rate_criterion_is_linted_and_approved_with_a_playtest_item(self):
        criteria = ['The season table sorts by wins and unit tests assert the order.',
                    "The live match view holds 60 fps and input-to-paint under 100 ms on the operator's Mac.",
                    'Saving and reloading a season keeps every result, covered by focused tests.']
        self.sup.upd('T1', acceptance=criteria)
        definitions = [dict(t, acceptance=criteria) if t['id'] == 'T1' else t
                       for t in json.loads((self.root / 'tasks.json').read_text())]
        self.sup.sync_tasks(definitions)
        notes = json.loads(self.sup.setting('human_verification_note:T1'))
        self.assertEqual([n['criterion'] for n in notes], ['2'])
        self.assertIn('frame rate', notes[0]['signals'])
        self.assertIn("criterion 2 names the operator's machine", self.sup.common_context(self.sup.task('T1')))
        self.sup.sync_tasks(definitions)
        lint = self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'HUMAN VERIFICATION: T1 %'").fetchone()[0]
        self.assertEqual(lint, 1)
        mark = {'criterion': '2', 'item': '', 'basis': 'hardware',
                'reason': "Frame timing needs the operator's Mac; the sandbox browser cannot produce it."}
        task = self.convergent_review([], verdict='approve', human=[mark])
        self.assertEqual(task['state'], 'approved')
        self.assertEqual(task['findings'], [])
        pending = self.sup.pending_human_checks()
        self.assertEqual(pending, [])
        self.sup.upd('T1', state='done')
        pending = self.sup.pending_human_checks()
        self.assertEqual([(r['task'], r['sha'], [i['criterion'] for i in r['items']]) for r in pending],
                         [('T1', 'a' * 40, ['2'])])
        message = runner.playtest_message({'candidate_sha': 'a' * 40, 'human_verification': [
            dict(pending[0]['items'][0], task='T1', sha='a' * 40)]}, self.root / 'release')
        self.assertIn("Human verification (1): T1 criterion 2 (hardware): Frame timing needs the operator's Mac", message)
        with patch.object(self.sup, 'git', return_value=(1, '', '')), patch.object(runner, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        self.assertIn('- HUMAN CHECK T1 criterion 2 (hardware)', path.read_text())

    def test_human_verification_on_a_testable_criterion_or_most_criteria_invalidates_the_review(self):
        criteria = ['The season table sorts by wins and unit tests assert the order.',
                    "The live match view holds 60 fps on the operator's Mac.",
                    'The match log feels satisfying to read after a full game.']
        self.sup.upd('T1', acceptance=criteria)
        reason = 'Needs a human.'
        cases = [
            [{'criterion': '1', 'item': '', 'basis': 'perception', 'reason': reason}],
            [{'criterion': '2', 'item': 'M12 frame rate checked by a headless PerformanceObserver script',
              'basis': 'hardware', 'reason': reason}],
            [{'criterion': '2', 'item': 'M3 overflow', 'basis': 'hardware', 'reason': reason}],
            [{'criterion': '2', 'item': '', 'basis': 'hardware', 'reason': reason},
             {'criterion': '3', 'item': '', 'basis': 'perception', 'reason': reason}],
            [{'criterion': '4', 'item': '', 'basis': 'hardware', 'reason': reason}],
            [{'criterion': '2', 'item': '', 'basis': 'hardware', 'reason': ' '}],
        ]
        testable = ['Saving then reloading a season preserves every result.',
                    'The live view holds 60 fps, verified by a headless PerformanceObserver script.',
                    "The live match view holds 60 fps on the operator's Mac.", 'The season table sorts by wins.']
        runs = [(criteria, marks) for marks in cases] + [
            (testable, [{'criterion': '1', 'item': '', 'basis': 'perception', 'reason': reason}]),
            (testable, [{'criterion': '2', 'item': 'frame rate 60 fps', 'basis': 'hardware', 'reason': reason}])]
        for acceptance, marks in runs:
            with self.subTest(marks=marks):
                self.sup.upd('T1', acceptance=acceptance, punch_list=None, review_history=None, failures=[], findings=None)
                self.sup.db.execute("DELETE FROM jobs")
                self.sup.db.commit()
                task = self.convergent_review([], verdict='approve', human=marks)
                self.assertEqual(task['state'], 'review_pending')
                self.assertEqual(task['approved_sha'], None)
                self.assertEqual(task['failures'][-1]['kind'], 'invalid_review')
                self.assertIn('human_verification', task['failures'][-1]['detail'])
                self.assertEqual(self.sup.pending_human_checks(), [])
        self.sup.upd('T1', acceptance=criteria)
        task = self.convergent_review([], verdict='approve', human=[
            {'criterion': '2', 'item': 'M12 frame rate 60 fps', 'basis': 'hardware', 'reason': reason}])
        self.assertEqual(task['state'], 'approved')

    def test_missing_prior_id_stays_open_without_invalidating_review_and_prompt_lists_stable_ids(self):
        first = self.convergent_review([self.finding()])
        finding_id = first['punch_list'][0]['id']
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.upd('T1', findings=[])
        with patch.object(self.sup, 'git', return_value=''):
            prompt = self.sup.review_prompt(self.sup.task('T1'), 'claude', str(self.work))
        self.assertIn(finding_id, prompt)
        self.assertIn('LAST_REVIEWED_SHA', prompt)
        result = self.convergent_review([], prior=[], verdict='approve')
        self.assertNotEqual(result['state'], 'review_pending')
        self.assertEqual(len(result['review_history']), 2)
        self.assertEqual(result['punch_list'][0]['status'], 'unresolved')
        self.assertTrue(any('omitted 1 punch-list id' in r[0] for r in self.sup.db.execute('SELECT message FROM events')))

    def test_out_of_diff_new_major_is_demoted_and_does_not_block_approval(self):
        self.convergent_review([self.finding()])
        diff = '+++ b/src/state.py\n@@ -7,0 +8,1 @@\n+fixed\n'
        result = self.convergent_review([self.finding('Existing unrelated issue', 'src/state.py:10')], diff=diff)
        self.assertEqual(result['state'], 'approved')
        self.assertEqual(result['findings'][0]['severity'], 'minor')
        self.assertEqual(result['last_review_result']['verdict'], 'approve')
        self.assertEqual(result['review_history'][-1]['new'], 1)
        self.assertEqual(result['review_history'][-1]['new_serious'], 0)
        self.assertEqual(len(self.sup.open_followups()), 1)
        self.assertTrue(any('outside last-reviewed diff' in r[0] for r in self.sup.db.execute('SELECT message FROM events')))

    def test_uncited_major_is_demoted_on_first_review_and_invalid_indices_do_not_count(self):
        for citation in ('', '0', '2', 'docs/UNREFERENCED.md#Rule'):
            with self.subTest(citation=citation):
                self.assertFalse(self.sup.cited_finding(self.sup.task('T1'), self.finding(criterion=citation)))
        result = self.convergent_review([self.finding(criterion='')])
        self.assertEqual(result['state'], 'approved')
        self.assertEqual(result['findings'][0]['severity'], 'minor')
        self.assertTrue(any('uncited acceptance' in r[0] for r in self.sup.db.execute('SELECT message FROM events')))

    def test_referenced_document_rule_is_a_valid_citation(self):
        self.sup.upd('T1', acceptance=['Follow docs/OPERATIONS.md and its recovery rules.'])
        with patch.object(self.sup, 'git', return_value='## Recovery\nKeep evidence.'):
            self.assertTrue(self.sup.cited_finding(self.sup.task('T1'), self.finding(criterion='docs/OPERATIONS.md#Recovery')))
            self.assertFalse(self.sup.cited_finding(self.sup.task('T1'), self.finding(criterion='docs/OPERATIONS.md#Invented rule')))
        self.assertFalse(self.sup.cited_finding(self.sup.task('T1'), self.finding(criterion='OPERATIONS.md#Recovery')))

    def test_reproduced_regression_can_block_outside_diff_but_needs_all_evidence(self):
        self.convergent_review([self.finding('First'), self.finding('Second')])
        regression = {'steps': 'Run the save fixture, restart and load slot 1.',
                      'before': 'The prior SHA retains the saved score.', 'after': 'The candidate resets it to zero.'}
        result = self.convergent_review([self.finding(regression=regression)])
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(result['review_history'][-1]['new'], 1)
        self.assertFalse(self.sup.reproduced_regression(self.finding(regression={'steps': 'Run it'})))

    def test_changed_review_lines_use_candidate_lines_for_real_git_diff(self):
        def git(*args):
            return self.sup.git(self.work, *args).strip()
        git('init', '-q')
        git('config', 'user.email', 'unit@example.invalid')
        git('config', 'user.name', 'Unit')
        path = self.work / 'state with ü and spaces.py'
        path.write_text('one\ntwo\nthree\nfour\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        before = git('rev-parse', 'HEAD')
        path.write_text('one\nchanged\nthree\n')
        git('add', '.')
        git('commit', '-qm', 'candidate')
        changed = self.sup.changed_review_lines(self.work, before, git('rev-parse', 'HEAD'))
        self.assertEqual(changed[path.name], [(2, 3), (3, 3)])

    def test_dispute_only_repair_returns_the_unchanged_candidate_to_review_until_upheld_twice(self):
        git, base, previous = self.repair_task()
        finding_id = 'R9-F1'
        for round_number, action in ((1, 'disputed'), (2, 'cannot_in_environment')):
            job = self.launch_repair()
            task = self.finish_repair(job, [{'id': finding_id, 'action': action, 'evidence': 'Argument %d.' % round_number}])
            self.assertEqual((task['state'], task['candidate_sha'], task['attempt']), ('review_pending', previous, 2),
                             task['failures'])
            self.assertEqual((task['repair']['lines'], task['repair']['from'], task['repair']['to']), (0, previous, previous))
            self.assertEqual([d['evidence'] for d in self.sup.review_context(task)['disputes']], ['Argument %d.' % round_number])
            task = self.convergent_review([], candidate=previous, rulings=[
                {'id': finding_id, 'ruling': 'upheld', 'reason': 'Reason %d.' % round_number}],
                prior=[{'id': finding_id, 'status': 'unresolved', 'evidence': 'Still loses the value.'}])
            self.sup.upd('T1', base_sha=base)
        self.assertEqual((task['state'], task['punch_list'][0]['upheld']), ('blocked', 2))
        for text in ('Argument 1.', 'Reason 1.', 'Argument 2.', 'Reason 2.', '1. A meaningful behavior works.'):
            self.assertIn(text, task['question'])
        self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM jobs WHERE kind='build'").fetchone()[0], 2)

    def test_withdrawn_dispute_closes_the_finding_and_missing_ruling_invalidates_review(self):
        finding_id = self.convergent_review([self.finding()])['punch_list'][0]['id']
        self.dispute(finding_id, 'd' * 40, 'Criterion 1 does not cover saved values.')
        with patch.object(self.sup, 'git', return_value=''):
            self.sup.upd('T1', candidate_sha='d' * 40)
            prompt = self.sup.review_prompt(self.sup.task('T1'), 'claude', str(self.work))
        self.assertIn('DISPUTES:', prompt)
        self.assertIn('Criterion 1 does not cover saved values.', prompt)
        prior = [{'id': finding_id, 'status': 'unresolved', 'evidence': 'Still loses the value.'}]
        task = self.convergent_review([], prior=prior, candidate='d' * 40)
        self.assertEqual(task['state'], 'review_pending')
        self.assertIn('dispute_rulings must rule on every disputed id', task['failures'][-1]['detail'])
        task = self.convergent_review([], prior=prior, verdict='approve', candidate='d' * 40, rulings=[
            {'id': finding_id, 'ruling': 'withdrawn', 'reason': 'Saved values are outside criterion 1.'}])
        self.assertEqual(task['state'], 'approved')
        self.assertEqual(task['punch_list'][0]['status'], 'withdrawn')
        self.assertEqual(task['punch_list'][0]['disputes'][0]['ruling'], 'withdrawn')
        self.assertEqual(self.sup.review_context(task)['prior'], [])

    def test_rejected_builds_escalate_once_to_the_other_provider_with_all_evidence(self):
        tail = 'x' * 2000 + ' REPAIR INSTRUCTION AT THE END'
        earlier = {'kind': 'checks_failed', 'detail': 'Earlier check failure ' + tail, 'counted': True, 'at': '-'}
        self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,candidate_sha,outcome,created_at) "
                            "VALUES ('T1','review','claude','finished',?,?,1)", ('b' * 40, json.dumps(
                                {'kind': 'ok', 'result': {'verdict': 'revise', 'reviewed_sha': 'b' * 40, 'findings': [
                                    {'severity': 'major', 'file': 'src/a.py', 'detail': 'First rejected design'}]}})))
        self.sup.db.commit()
        task = self.reject('claude', [{'severity': 'blocking', 'file': 'src/s.py', 'detail': 'Approved but serious'},
                                    {'severity': 'major', 'file': 'src/s.py', 'detail': 'Another initial defect'}],
                           verdict='approve', attempt=1)
        self.assertEqual((task['state'], task['provider']), ('queued', 'codex'))
        many = [{'severity': 'major', 'file': 'src/b.py', 'detail': 'Finding 0 ' + tail}]
        task = self.reject('claude', many, failures=[earlier])
        self.assertEqual((task['state'], task['provider'], task['attempt'], task['review_attempt']), ('queued', 'claude', 0, 0))
        self.assertEqual(self.sup.reviewer_for(task), 'codex')
        self.assertEqual([r[0] for r in self.escalation_events()], ['escalated to claude after 3 rejected builds'])
        prompt = self.sup.build_prompt(task)
        for text in ['Reconsider the approach', 'First rejected design', 'Approved but serious',
                     'Earlier check failure ' + tail, 'Finding 0 ' + tail]:
            self.assertIn(text, prompt)
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')),\
                patch.object(self.sup, 'launch_build') as build, patch.object(self.sup, 'launch_review') as review:
            self.sup.dispatch()
            build.assert_called_once()
            self.assertEqual(build.call_args.args[0]['provider'], 'claude')
            self.sup.upd('T1', state='review_pending')
            self.sup.dispatch()
            self.assertEqual(review.call_args.args[1], 'codex')

    def test_mixed_severity_approval_keeps_minor_findings_in_the_escalated_prompt(self):
        mixed = [{'severity': 'major', 'file': 'src/m.py', 'detail': 'Major in mixed approval'},
                 {'severity': 'major', 'file': 'src/m.py', 'detail': 'Second major in mixed approval'},
                 {'severity': 'minor', 'file': 'src/m.py', 'detail': 'Minor in mixed approval'}]
        for sha, decision in (('c' * 40, None), ('d' * 40, json.dumps({'verdict': 'revise', 'findings': mixed[:1]}))):
            history = [dict(f, detail='%s %s' % (f['detail'], sha[0])) for f in mixed]
            self.sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,candidate_sha,outcome,decision,created_at) "
                                "VALUES ('T1','review','claude','finished',?,?,?,1)", (sha, json.dumps(
                                    {'kind': 'ok', 'result': {'verdict': 'approve', 'reviewed_sha': sha,
                                                              'findings': history}}), decision))
        self.sup.db.commit()
        task = self.reject('claude', mixed, verdict='approve', attempt=1)
        self.assertEqual(task['state'], 'queued')
        self.assertIn('Minor in mixed approval', [f['detail'] for f in task['findings']])
        task = self.reject('claude', [{'severity': 'major', 'file': 'src/n.py', 'detail': 'Final rejection'}])
        self.assertEqual((task['state'], task['provider']), ('queued', 'claude'))
        prompt = self.sup.build_prompt(task)
        for text in ('Major in mixed approval', 'Minor in mixed approval', 'Final rejection') + tuple(
                '%s in mixed approval %s' % (s, c) for s in ('Major', 'Minor') for c in 'cd'):
            self.assertIn(text, prompt)

    def test_declared_mode_rejects_undeclared_extension_then_records_declared_one(self):
        self.sup.cfg.allow_owned_overlap = True
        self.sup.cfg.ownership_mode = 'declared'
        git, base, _ = self.candidate_repo()
        (self.work / 'lib').mkdir()
        (self.work / 'lib/caller.py').write_text('from src.value import VALUE\n')
        _, task = self.finish_scoped_build([{'path': 'src/value.py', 'reason': 'Already owned.'}])
        self.assertEqual((task['state'], task['attempt'], task['failures'][-1]['kind']), ('queued', 0, 'invalid_build'))
        self.assertIn('missing from scope_extensions: lib/caller.py', task['failures'][-1]['detail'])
        self.assertEqual((git('rev-parse', 'HEAD'), task['owned_paths']), (base, ['src/']))
        self.assertTrue((self.work / 'lib/caller.py').exists())
        job, task = self.finish_scoped_build([{'path': 'lib/caller.py', 'reason': 'Caller of the\nmigrated API.'}])
        self.assertEqual(task['state'], 'review_pending', task['failures'])
        self.assertEqual(task['owned_paths'], ['src/', 'lib/caller.py'])
        self.assertEqual([(e['path'], e['reason'], e['job']) for e in task['scope_extensions']],
                         [('lib/caller.py', 'Caller of the migrated API.', job['id'])])
        self.assertEqual(git('diff', '--name-only', base, task['candidate_sha']).split(), ['lib/caller.py', 'src/value.py'])
        self.assertTrue(any('SCOPE EXTENDED by build job %d' % job['id'] in e['message'] and 'lib/caller.py' in e['message']
                            for e in self.sup.status_data()['events']))
        prompt = self.sup.review_prompt(task, 'claude', str(self.work))
        self.assertIn('- lib/caller.py (job %d): Caller of the migrated API.' % job['id'], prompt)
        self.assertIn('unnecessary for the acceptance criteria or larger than needed', prompt)

    def test_strict_mode_keeps_ownership_failures_and_prompts_unchanged(self):
        git, base, _ = self.candidate_repo()
        (self.work / 'lib').mkdir()
        (self.work / 'lib/caller.py').write_text('x = 1\n')
        prompt = self.sup.build_prompt(self.sup.task('T1'))
        self.assertIn('Owned paths needed: <comma-separated paths>', prompt)
        self.assertNotIn('DECLARED OWNERSHIP', prompt)
        self.assertNotIn('scope_extensions', prompt)
        _, task = self.finish_scoped_build()
        self.assertEqual((task['state'], task['attempt'], task['failures'][-1]['kind']), ('queued', 1, 'ownership'))
        self.assertEqual((task['owned_paths'], task['scope_extensions']), (['src/'], []))
        self.sup.cfg.ownership_mode = 'declared'
        prompt = self.sup.build_prompt(self.sup.task('T1'))
        self.assertIn('never ask for ownership; extend and declare', prompt)
        self.assertIn('Ask a question only for product direction, an irreversible or external action, or a missing '
                      'environment capability.', prompt)
        self.assertNotIn('Owned paths needed:', prompt)
