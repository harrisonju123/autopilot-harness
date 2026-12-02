import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('unblock_autopilot', Path(__file__).resolve().parents[1] / 'harness/autopilot.py')
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)
unblock = core.unblock


class UnblockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        load = patch.object(core.capacity.os, 'getloadavg', return_value=(0, 0, 0))
        load.start()
        self.addCleanup(load.stop)
        self.home = self.root / 'home'
        self.env = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'fixture', 'repo': str(self.root / 'repo'), 'github_repo': 'fixture/repo', 'base_branch': 'main',
            'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'),
            'guard': '/bin/true', 'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'checks': [], 'game_check': None, 'billing': 'subscription-login-only', 'api_fallback': False,
            'protected_paths': ['harness/release.py'], 'autonomy': {'selfhost_config': str(self.config)},
        }))
        self.tasks = [dict(id=tid, title=tid + ' fixture', provider='codex', depends_on=[],
                           owned_paths=[path], acceptance=['The fixture behavior works.'])
                      for tid, path in [('T1', 'src/one.py'), ('T2', 'src/two.py'), ('FIX-fixture', 'harness/fix.py')]]
        (self.root / 'tasks.json').write_text(json.dumps(self.tasks))
        self.sup = core.Supervisor(self.config)
        self.sup.init()
        self.addCleanup(self.sup.close)
        clock = patch.object(core, 'now', return_value=200000.0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def block(self, text='Unclear cause', **fields):
        if fields:
            self.sup.upd('T1', **fields)
        self.sup.block(self.sup.task('T1'), text)
        return unblock.get(self.sup, 'T1')

    def run_recovery(self, ready=True):
        with patch.object(self.sup, 'block_environment_probe', return_value=True):
            unblock.tick(self.sup, ready)

    def messages(self, tid='T1'):
        return [r[0] for r in self.sup.db.execute('SELECT message FROM events WHERE task_id=?', (tid,))]

    def receipt(self, record, cls='obsolete', **fields):
        return dict(signature=record['signature'], **{'class': cls}, evidence='Task T2 covers all acceptance criteria.',
                    covering_tasks=['T2'] if cls == 'obsolete' else [], direction='', fix_task='',
                    options=['Keep the default.', 'Use the reversible alternative.'] if cls == 'product_question' else [],
                    recommendation='Use the default.' if cls == 'product_question' else '', low_risk=False, **fields)

    def install_judgement(self, record, data, purpose=None):
        definition = unblock.task_definition(self.sup, self.sup.task('T1'), record,
                                              purpose or ('decision' if data['class'] == 'product_question' else 'diagnosis'))
        tid = self.sup.queue_unblock(definition)
        sha = 'a' * 40
        review = dict(verdict='approve', reviewed_sha=sha, findings=[], checks=[], summary='Approved')
        self.sup.upd(tid, state='done', candidate_sha=sha, approved_sha=sha, reviewed_sha=sha,
                     last_review_result=review, pr_url='https://example.invalid/pr/1')
        record['judgement_task'] = tid
        unblock.save(self.sup, 'T1', record)
        def show(cwd, *args, **kwargs):
            if args[0] == 'show':
                return json.dumps(data) if args[1].endswith('.json') else 'Reviewed decision memo with evidence.'
            raise AssertionError(args)
        return tid, patch.object(self.sup, 'git', side_effect=show)

    def test_deterministic_classes_record_evidence_and_strategy(self):
        cases = [
            ('HARNESS BUG: duplicate failure', {}, 'harness_bug'),
            ('Review did not converge', {}, 'non_convergence'),
            ('network unavailable', {}, 'environment'),
            ('Integration conflicted', {'conflict': {'state': 'pending', 'main': 'b' * 40}}, 'stale_main_conflict'),
            ('Requires an unreleased harness capability', {}, 'missing_infrastructure'),
            ('Worker question: Which default?', {}, 'product_question'),
            ('Wait on T2', {'depends_on': ['T2']}, 'dependency'),
            ('Task looks obsolete', {}, 'diagnosis'),
        ]
        self.sup.upd('T2', state='blocked', question='Another cause')
        for text, fields, expected in cases:
            with self.subTest(expected=expected):
                self.sup.db.execute("DELETE FROM settings WHERE key='unblock:T1'")
                self.sup.upd('T1', state='queued', conflict=None, depends_on=[], hold_reason=None)
                record = self.block(text, **fields)
                self.assertEqual(record['class'], expected)
                self.assertTrue(record['evidence'])
                self.assertTrue(record['strategy'])
                self.assertTrue(any('classified ' + expected in m for m in self.messages()))

    def test_identical_failures_are_harness_bug(self):
        self.sup.add_failure(self.sup.task('T1'), 'validation', 'missing /tmp/a 123', counted=True)
        self.sup.add_failure(self.sup.task('T1'), 'validation', 'missing /tmp/b 456', counted=True)
        self.assertEqual(unblock.get(self.sup, 'T1')['class'], 'harness_bug')

    def test_connectivity_failures_override_legacy_harness_bug_labels(self):
        failures = [
            'Could not resolve host: github.com',
            'Could not resolve proxy: proxy.example.invalid',
            "Couldn't resolve hostname api.github.com",
            'error connecting to api.github.com',
            'check your internet connection',
            'network is unreachable',
            'network unavailable',
            'connection timed out',
            'Failed to connect to github.com port 443',
            'Temporary failure in name resolution',
            'getaddrinfo failed',
            'Name or service not known',
            'nodename nor servname provided, or not known',
            'DNS lookup failed',
            'DNS error',
            'network access blocked',
            'dial tcp: lookup api.github.com: no such host',
            'GitHub connectivity failure',
            'ENOTFOUND api.github.com',
            'EAI_AGAIN api.github.com',
            'ECONNRESET',
            'ECONNREFUSED',
            'ENETUNREACH',
            'EHOSTUNREACH',
            'ETIMEDOUT',
        ]
        for detail in failures:
            with self.subTest(detail=detail):
                self.sup.upd('T1', state='queued', failures=[])
                for _ in range(2):
                    self.assertFalse(self.sup.add_failure(self.sup.task('T1'), 'integration', detail, counted=False))
                for signal in (detail, 'HARNESS BUG: Consecutive integration failures with normalized detail ' + json.dumps(detail)):
                    record = self.block(signal)
                    self.assertEqual(record['class'], 'environment')
                    self.assertEqual(record['strategy'], unblock.STRATEGIES['environment'])
                self.assertIsNone(self.sup.task('T1')['hold_reason'])
        self.assertFalse(any(m.startswith('HARNESS BUG:') for m in self.messages()))

    def test_legacy_connectivity_block_retries_after_environment_probe_passes(self):
        self.block('HARNESS BUG: Consecutive integration failures: could not resolve host: github.com')
        with patch.object(self.sup, 'block_environment_probe', return_value=None), \
                patch.object(self.sup, 'block_queue_peer') as peer:
            unblock.tick(self.sup)
        peer.assert_not_called()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.clock.return_value += 120
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertIsNone(self.sup.task('T1')['hold_reason'])
        self.assertTrue(self.sup.setting('unblock_retry:T1:environment'))
        self.assertFalse(unblock.get(self.sup, 'T1')['active'])

    @patch.object(core.capacity, 'process_table', return_value={
        os.getpid(): {'start': 'supervisor-start', 'command': 'unit-supervisor'}})
    def test_recovery_owned_path_requests_stay_blocked_through_auto_answer_and_cli(self, processes):
        (self.root / 'repo').mkdir()
        result = dict(status='blocked', summary='Extend ownership to lib/helper.py.',
                      question='Recommendation: Grant ownership of lib/helper.py.\nOwned paths needed: lib/helper.py')
        for mode in ('strict', 'declared'):
            raw = json.loads(self.config.read_text())
            raw['ownership_mode'] = mode
            self.config.write_text(json.dumps(raw))
            self.sup.cfg.ownership_mode = mode
            for purpose in ('diagnosis', 'decision'):
                with self.subTest(mode=mode, purpose=purpose):
                    definition = unblock.task_definition(self.sup, self.sup.task('T1'),
                                                         {'signature': ('a' if mode == 'strict' else 'b') * 16,
                                                          'class': 'diagnosis'}, purpose)
                    tid = self.sup.queue_unblock(definition)
                    self.sup.upd(tid, state='building', attempt=1)
                    task = self.sup.task(tid)
                    self.assertIsNone(self.sup.auto_answer_plan(task, result))
                    jid, _ = self.sup.create_job(task, 'build', 'codex', str(self.root / 'repo'), 1, '', core.BUILD_SCHEMA)
                    self.sup.finish_build(self.sup.job_row(jid), task, {'kind': 'ok', 'result': result})
                    blocked = self.sup.task(tid)
                    self.assertEqual(blocked['state'], 'blocked')
                    self.assertEqual(blocked['owned_paths'], definition['owned_paths'])
                    self.assertEqual(blocked['acceptance'], definition['acceptance'])
                    self.assertEqual(blocked['attempt'], 1)
                    for command in (['answer', tid, 'Proceed', '--add-owned', 'lib/helper.py'],
                                    ['answer', tid, '--accept-recommendation'],
                                    ['amend', tid, '--add-owned', 'lib/helper.py']):
                        with patch('sys.stderr') as stderr:
                            self.assertEqual(core.main(['--config', str(self.config), *command]), 2)
                        self.assertTrue(any('cannot gain owned paths' in str(call) for call in stderr.write.call_args_list))
                        self.assertEqual(self.sup.task(tid), blocked)
                    self.sup.answer(tid, 'Keep recovery within the memo.')
                    self.assertEqual(self.sup.task(tid)['owned_paths'], definition['owned_paths'])

    def test_current_question_and_dispute_override_retained_history(self):
        histories = [
            {'failures': [dict(kind=kind, detail='old failure')]}
            for kind in ('timeout', 'check_lost')
        ] + [
            {'failures': [dict(kind='validation', detail='same failure')] * 2},
            {'review_history': [dict(verdict='revise', new=2, total=2)] * 2},
            {'review_history': [dict(verdict='revise', new=2, total=11)]},
        ]
        for fields in histories:
            for question in ('Worker question: Which default?', 'DISPUTE: upheld finding needs a decision'):
                with self.subTest(fields=fields, question=question):
                    self.sup.upd('T1', failures=[], review_history=[])
                    self.block('Earlier block', **fields)
                    self.sup.resume(task_id='T1')
                    self.clock.return_value += 600
                    self.sup.upd('T1', attempt=2, candidate_sha='a' * 40, base_sha='b' * 40)
                    self.sup.block(self.sup.task('T1'), question, announce=False)
                    with patch.object(unblock, 'judgement', return_value=None) as judgement, \
                            patch.object(self.sup, 'block_queue_peer') as peer:
                        self.run_recovery()
                    self.assertEqual(judgement.call_args.args[-1], 'decision')
                    peer.assert_not_called()
                    task = self.sup.task('T1')
                    record = unblock.get(self.sup, 'T1')
                    self.assertEqual(record['class'], 'product_question')
                    self.assertEqual((task['state'], task['question'], task['attempt']), ('blocked', question, 2))
                    self.assertIsNone(task['hold_reason'])
                    self.assertIsNone(self.sup.task('SPLIT-T1'))
                    self.assertFalse(any(t['id'].startswith('DIAG-') for t in self.sup.tasks()))

    def test_old_failures_and_reviews_do_not_classify_a_new_unrelated_block(self):
        self.block('Earlier block', failures=[dict(kind='timeout', detail='old failure')],
                   review_history=[dict(verdict='revise', new=2, total=11)] * 2)
        self.sup.resume(task_id='T1')
        self.assertEqual(self.block('New unclear cause')['class'], 'diagnosis')
        self.sup.resume(task_id='T1')
        self.sup.upd('T1', failures=[dict(kind='validation', detail='same failure')] * 2, depends_on=['T2'])
        self.sup.block(self.sup.task('T2'), 'Worker question: Which default?')
        self.run_recovery()
        self.assertEqual(unblock.get(self.sup, 'T1')['class'], 'dependency')
        self.assertEqual(self.sup.task('T1')['state'], 'queued')

    def test_current_failure_kind_classifies_environment(self):
        for kind in ('timeout', 'check_lost'):
            with self.subTest(kind=kind):
                self.sup.upd('T1', state='queued', attempt=self.sup.cfg.max_attempts, failures=[])
                self.sup.fail_build(self.sup.task('T1'), kind, 'current failure')
                self.assertEqual(unblock.get(self.sup, 'T1')['class'], 'environment')

    def test_classification_uses_only_the_leading_signal(self):
        signals = [('HARNESS BUG: duplicate failure', 'harness_bug'),
                   ('Worker question: Which default?', 'product_question'),
                   ('DISPUTE: upheld finding', 'product_question'),
                   ('Review did not converge', 'non_convergence'),
                   ('Requires an unreleased harness capability', 'missing_infrastructure'),
                   ('network sandbox toolchain flaky check', 'environment')]
        plain = 'Review requested revisions after 3 build attempts; evidence preserved.'
        escalation = dict(from_provider='codex', to='claude', after=3)
        escalation['from'] = escalation.pop('from_provider')
        for signal, expected in signals:
            with self.subTest(signal=signal):
                task = self.sup.task('T1')
                task.update(question=signal, hold_reason=None)
                self.assertEqual(unblock.classify(self.sup, task)[0], expected)
                task['question'] = self.sup.escalated_question(task, escalation, signal)
                self.assertEqual(unblock.classify(self.sup, task)[0], expected)
                task.update(findings=[dict(severity='major', file='src/one.py:1', detail=signal)])
                task['question'] = self.sup.escalated_question(task, escalation, plain)
                self.assertEqual(unblock.classify(self.sup, task)[0], 'diagnosis')
                task.update(question=plain + '\n' + signal, hold_reason=signal)
                self.assertEqual(unblock.classify(self.sup, task)[0], 'diagnosis')
                task['question'] = 'DISPUTE: upheld finding\nBuilder: ' + signal + '\nReviewer: ' + signal
                self.assertEqual(unblock.classify(self.sup, task)[0], 'product_question')
                task.update(question=None, hold_reason=signal)
                self.assertEqual(unblock.classify(self.sup, task)[0], 'diagnosis')

    def test_worker_question_wrapper_uses_its_introduced_first_line(self):
        task = self.sup.task('T1')
        for suffix in ('HARNESS BUG', 'network sandbox', 'DISPUTE:', 'Review did not converge', 'missing infrastructure'):
            with self.subTest(suffix=suffix):
                question = 'Which default?\nDetail: ' + suffix
                task['question'] = self.sup.worker_question_block(task, dict(question=question, summary=''))
                self.assertEqual(unblock.classify(self.sup, task)[0], 'product_question')
                task['question'] = self.sup.escalated_question(task, {'from': 'codex', 'to': 'claude', 'after': 3},
                                                             task['question'])
                self.assertEqual(unblock.classify(self.sup, task)[0], 'product_question')

    def test_unknown_queues_one_reviewed_diagnosis_across_restart(self):
        record = self.block()
        self.run_recovery()
        tid = unblock.get(self.sup, 'T1')['judgement_task']
        self.assertEqual(self.sup.task(tid)['state'], 'queued')
        self.assertEqual(len(self.sup.task(tid)['owned_paths']), 2)
        self.sup.close()
        self.sup = core.Supervisor(self.config)
        self.sup.open_db()
        self.addCleanup(self.sup.close)
        self.clock.return_value += 600
        self.run_recovery()
        self.assertEqual(unblock.get(self.sup, 'T1')['judgement_task'], tid)
        self.assertEqual(sum(t['id'].startswith(unblock.PREFIX) for t in self.sup.tasks()), 1)
        self.assertEqual(unblock.get(self.sup, 'T1')['signature'], record['signature'])

    def test_recovery_tasks_never_spawn_recursive_diagnoses(self):
        self.block()
        self.run_recovery()
        tid = unblock.get(self.sup, 'T1')['judgement_task']
        self.sup.block(self.sup.task(tid), 'Worker question: unavailable information')
        self.clock.return_value += 600
        self.run_recovery()
        self.assertEqual(sum(t['id'].startswith(unblock.PREFIX) for t in self.sup.tasks()), 1)
        self.assertIn('bounded recovery task stopped', unblock.get(self.sup, tid)['strategy'])

    def test_obsolete_cannot_supersede_without_merged_judgement(self):
        record = self.block('Obsolete because T2 has the same title')
        self.run_recovery()
        tid = unblock.get(self.sup, 'T1')['judgement_task']
        self.sup.upd(tid, state='approved', approved_sha='a' * 40)
        self.clock.return_value += 600
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertEqual(record['class'], 'diagnosis')

    def test_reviewed_obsolete_judgement_uses_supersede_command(self):
        record = self.block('Scope covered by later direction')
        tid, evidence = self.install_judgement(record, self.receipt(record))
        with evidence:
            self.run_recovery()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'superseded')
        self.assertEqual(task['superseded_by'], ['T2'])
        self.assertTrue(any('reviewed obsolete judgement ' + tid in m for m in self.messages()))

    def test_modified_or_wrong_sha_judgement_fails_closed(self):
        record = self.block()
        tid, evidence = self.install_judgement(record, self.receipt(record))
        with evidence:
            self.sup.upd(tid, reviewed_sha='b' * 40)
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertIn('exact-SHA', unblock.get(self.sup, 'T1')['error'])
        self.sup.upd(tid, reviewed_sha='a' * 40)
        self.clock.return_value += 600
        with patch.object(self.sup, 'git', side_effect=lambda cwd, *a: '{} ' if a[1].startswith('a' * 40) else '{}'):
            self.run_recovery()
        self.assertIn('changed since independent review', unblock.get(self.sup, 'T1')['error'])

    def test_recovery_receipts_and_promoted_fixes_require_passing_review_checks(self):
        self.prepare_promoted_fix()
        record = self.block()
        tid, evidence = self.install_judgement(record, self.receipt(record))
        for target in (tid, 'FIX-fixture'):
            review = self.sup.task(target)['last_review_result']
            review['checks'] = [dict(command='required check', result='fail', details='Failed')]
            self.sup.upd(target, last_review_result=review)
        with evidence, patch.object(core.Supervisor, 'is_ancestor', return_value=True):
            self.run_recovery()
            self.assertIsNone(unblock.promoted_fix(self.sup, 'FIX-fixture'))
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertIn('clean independent review', unblock.get(self.sup, 'T1')['error'])

    def test_non_convergence_uses_existing_split_path(self):
        self.block('Review did not converge', candidate_sha='a' * 40, base_sha='b' * 40)
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'superseded')
        self.assertIsNotNone(self.sup.task('SPLIT-T1')['split_plan'])
        self.assertEqual(self.sup.task('T1')['candidate_sha'], 'a' * 40)

    def test_split_plan_non_convergence_queues_one_diagnosis_without_reblocking(self):
        self.sup.upd('T1', split_plan={'task': 'X'}, candidate_sha='a' * 40, base_sha='b' * 40, state='reviewing')
        self.sup.queue_split(self.sup.task('T1'))
        for _ in range(5):
            self.clock.return_value += 120
            self.run_recovery()
        self.assertEqual(sum(m.startswith('BLOCKED: Review did not converge') for m in self.messages()), 1)
        diagnoses = [t for t in self.sup.tasks() if t['id'].startswith('UNBLOCK-DIAGNOSIS-')]
        self.assertEqual(len(diagnoses), 1)
        self.assertIsNone(self.sup.task('SPLIT-T1'))
        self.assertIn(diagnoses[0]['id'], unblock.get(self.sup, 'T1')['strategy'])
        self.assertEqual(sum(m.startswith('UNBLOCK: await reviewed diagnosis') for m in self.messages()), 1)

    def test_single_provider_non_convergence_deferral_survives_restart(self):
        self.sup.cfg.providers.pop('claude')
        self.sup.upd('T1', candidate_sha='a' * 40, base_sha='b' * 40, state='reviewing')
        self.sup.queue_split(self.sup.task('T1'))
        for _ in range(3):
            self.clock.return_value += 120
            self.run_recovery()
        self.assertEqual(sum(m.startswith('BLOCKED: Review did not converge') for m in self.messages()), 1)
        record = unblock.get(self.sup, 'T1')
        self.assertEqual(record['class'], 'non_convergence')
        self.assertIn('reviewer-unavailable diagnosis deferral', record['strategy'])
        self.assertIn('two independent providers', record['error'])
        self.assertGreater(record['next_attempt'], self.clock.return_value)
        self.sup.close()
        raw = json.loads(self.config.read_text())
        second = raw['providers'].pop('claude')
        self.config.write_text(json.dumps(raw))
        self.sup = core.Supervisor(self.config)
        self.sup.open_db()
        self.addCleanup(self.sup.close)
        for _ in range(3):
            self.clock.return_value += 120
            self.run_recovery()
        self.assertEqual(sum(m.startswith('BLOCKED: Review did not converge') for m in self.messages()), 1)
        self.assertLessEqual(sum(m.startswith('UNBLOCK: recovery deferred') for m in self.messages()), 1)
        self.assertFalse(any(t['id'].startswith(unblock.PREFIX) for t in self.sup.tasks()))
        self.assertIsNone(self.sup.task('SPLIT-T1'))
        self.sup.cfg.providers['claude'] = second
        self.clock.return_value = unblock.get(self.sup, 'T1')['next_attempt'] + 1
        for _ in range(3):
            self.run_recovery()
            self.clock.return_value += 120
        diagnoses = [t for t in self.sup.tasks() if t['id'].startswith('UNBLOCK-DIAGNOSIS-')]
        self.assertEqual(len(diagnoses), 1)
        self.assertIn(diagnoses[0]['id'], unblock.get(self.sup, 'T1')['strategy'])
        self.assertEqual(sum(m.startswith('BLOCKED:') for m in self.messages()), 1)
        self.assertIsNone(self.sup.task('SPLIT-T1'))

    def test_unavailable_split_prerequisites_use_diagnosis_without_calling_split(self):
        for fields, protected in [({'candidate_sha': None}, False), ({'base_sha': None}, False),
                                  ({'split_plan': {'task': 'X'}}, False), ({}, True)]:
            with self.subTest(fields=fields, protected=protected):
                self.sup.upd('T1', candidate_sha='a' * 40, base_sha='b' * 40, split_plan=None)
                self.sup.upd('T1', **fields)
                if self.sup.task('T1')['state'] == 'blocked':
                    self.sup.resume(task_id='T1')
                self.block('Review did not converge')
                if protected:
                    self.sup.cfg.protected.append('docs/plans/')
                with patch.object(self.sup, 'queue_split') as split:
                    self.clock.return_value += 600
                    self.run_recovery()
                split.assert_not_called()
                record = unblock.get(self.sup, 'T1')
                self.assertIn('diagnosis', record['strategy'])
                if protected:
                    self.sup.cfg.protected.pop()

    def test_environment_retry_requires_probe_and_only_happens_once(self):
        self.block('network unavailable')
        with patch.object(self.sup, 'block_environment_probe', return_value=None):
            unblock.tick(self.sup)
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.clock.return_value += 600
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.block('network unavailable')
        self.clock.return_value += 600
        with patch.object(self.sup, 'block_queue_peer') as queue:
            self.run_recovery()
        self.assertTrue(queue.called)
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertTrue(unblock.get(self.sup, 'T1')['selfhost_task'].startswith('DIAG-'))

    def test_failed_environment_queues_tooling_diagnosis(self):
        self.block('flaky check')
        with patch.object(self.sup, 'block_environment_probe', return_value=False), patch.object(self.sup, 'block_queue_peer') as queue:
            unblock.tick(self.sup)
        self.assertTrue(queue.called)
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertFalse(self.sup.setting('unblock_retry:T1:environment'))

    def test_toolchain_failure_still_runs_recovery(self):
        self.block('toolchain unavailable')
        with patch.object(self.sup, 'reload_environment'), patch.object(self.sup, 'reload_tasks'), \
                patch.object(self.sup, 'reconcile_checks'), patch.object(self.sup, 'observe_activity'), \
                patch.object(self.sup, 'reconcile_jobs'), patch.object(core.journal, 'apply_completed'), \
                patch.object(self.sup, 'environment_ready', return_value=True), \
                patch.object(self.sup, 'toolchain_ready', return_value=False), \
                patch.object(self.sup, 'block_queue_peer') as queue, patch.object(self.sup, 'dispatch') as dispatch:
            self.sup.tick()
        queue.assert_called_once()
        dispatch.assert_not_called()

    def test_stale_main_conflict_resumes_retained_h012_path_once(self):
        self.block('Integration conflict', candidate_sha='a' * 40, base_sha='b' * 40,
                   conflict={'state': 'pending', 'main': 'c' * 40})
        self.run_recovery()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'queued')
        self.assertEqual(task['conflict']['state'], 'pending')
        self.assertEqual(task['candidate_sha'], 'a' * 40)
        self.block('Integration conflict')
        self.clock.return_value += 600
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertIn('judgement_task', unblock.get(self.sup, 'T1'))

    def prepare_promoted_fix(self):
        sha = 'b' * 40
        review = dict(verdict='approve', reviewed_sha=sha, checks=[], findings=[])
        self.sup.upd('FIX-fixture', state='done', candidate_sha=sha, approved_sha=sha,
                     reviewed_sha=sha, pr_url='https://example.invalid/pr/2', last_review_result=review)
        release = self.home / 'releases' / ('c' * 12)
        release.mkdir(parents=True)
        (release / 'RELEASE').write_text(json.dumps({'sha': 'c' * 40}))
        (self.home / 'current').symlink_to(release)
        (self.home / 'releases.json').write_text(json.dumps({'current': release.name}))
        return release

    def test_harness_bug_holds_queues_selfhost_and_releases_only_promoted_fix(self):
        self.prepare_promoted_fix()
        self.block('HARNESS BUG: wrong result')
        with patch.object(self.sup, 'block_queue_peer') as queue:
            self.run_recovery()
            self.clock.return_value += 600
            self.run_recovery()
        queue.assert_called_once()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'blocked')
        self.assertIsNotNone(task['hold_reason'])
        record = unblock.get(self.sup, 'T1')
        record['fix_task'] = 'FIX-fixture'
        unblock.save(self.sup, 'T1', record)
        self.clock.return_value += 600
        with patch.object(core.Supervisor, 'is_ancestor', return_value=False):
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.clock.return_value += 600
        with patch.object(core.Supervisor, 'is_ancestor', return_value=True):
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertIsNone(self.sup.task('T1')['hold_reason'])
        self.assertTrue(any('promoted release' in m for m in self.messages()))

    def test_missing_infrastructure_waits_for_reviewed_capability_and_promotion(self):
        self.prepare_promoted_fix()
        record = self.block('missing infrastructure')
        data = self.receipt(record, cls='missing_infrastructure')
        data['fix_task'] = 'FIX-fixture'
        _, evidence = self.install_judgement(record, data)
        with evidence, patch.object(core.Supervisor, 'is_ancestor', return_value=True):
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertIsNone(self.sup.task('T1')['hold_reason'])

    def test_recovery_applies_automatic_hold_once(self):
        for question in ('HARNESS BUG: wrong result', 'missing infrastructure'):
            with self.subTest(question=question):
                self.sup.upd('T1', hold_reason=None)
                self.block(question)
                with patch.object(self.sup, 'operator_task', wraps=self.sup.operator_task) as operator, \
                        patch.object(unblock, 'selfhost_diagnosis'), \
                        patch.object(unblock, 'judgement', return_value=None):
                    self.run_recovery()
                    self.clock.return_value += 120
                    self.run_recovery()
                self.assertEqual([call.args[0] for call in operator.call_args_list], ['hold'])

    def test_manual_hold_is_never_automatically_released(self):
        self.block('HARNESS BUG: wrong result')
        self.sup.operator_task('hold', 'T1', 'Operator investigation')
        with patch.object(unblock, 'promoted_fix', return_value='c' * 40):
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['hold_reason'], 'Operator investigation')
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')

    def test_dependency_waits_and_resumes_without_changing_prerequisites(self):
        self.sup.block(self.sup.task('T2'), 'Needs evidence')
        self.block('Waiting on T2', depends_on=['T2'])
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.sup.upd('T2', state='done')
        self.clock.return_value += 600
        self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertEqual(self.sup.task('T1')['depends_on'], ['T2'])

    def test_dependency_replacement_progress_and_wait_do_not_repeat_root_reminders(self):
        self.sup.upd('T1', depends_on=['T2'])
        self.sup.upd('T2', state='superseded', superseded_by=['FIX-fixture'])
        self.sup.block(self.sup.task('FIX-fixture'), 'Needs evidence')
        self.run_recovery()
        record = unblock.get(self.sup, 'T1')
        self.assertEqual(record['class'], 'dependency')
        self.clock.return_value += 600
        self.sup.upd('FIX-fixture', candidate_sha='a' * 40)
        self.run_recovery()
        self.assertGreater(unblock.get(self.sup, 'T1')['progress_at'], record['progress_at'])
        self.sup.resume(task_id='FIX-fixture')
        self.clock.return_value += 90000
        self.run_recovery()
        self.clock.return_value += 90000
        self.run_recovery()
        self.assertFalse(any('no progress for 24h' in m for m in self.messages()))
        self.assertIn('T1', [row['task'] for row in unblock.rows(self.sup)])
        self.sup.upd('FIX-fixture', state='done')
        self.clock.return_value += 600
        self.run_recovery()
        self.assertFalse(unblock.get(self.sup, 'T1')['active'])

    def test_product_question_memo_notifies_once_and_requires_opt_in_to_assume(self):
        record = self.block('Worker question: Which default?', attempt=1, review_attempt=2, integration_attempt=1,
                            infra_failures=1, candidate_sha='c' * 40, base_sha='b' * 40,
                            build_worktree=str(self.root / 'retained-tree'))
        data = self.receipt(record, cls='product_question')
        data['low_risk'] = True
        tid, evidence = self.install_judgement(record, data)
        with evidence:
            self.run_recovery()
            self.clock.return_value += 600
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertTrue(self.sup.task(tid)['owned_paths'][0].startswith('docs/decisions/'))
        notices = [m for m in self.messages() if m.startswith('BLOCKED:') and 'Decision memo' in m]
        self.assertEqual(len(notices), 1)
        self.sup.cfg.raw['assume_low_risk_decisions'] = True
        self.clock.return_value += 600
        with evidence:
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        task = self.sup.task('T1')
        self.assertEqual((task['attempt'], task['review_attempt'], task['integration_attempt'], task['infra_failures']),
                         (1, 2, 1, 1))
        self.assertEqual((task['candidate_sha'], task['base_sha'], task['build_worktree']),
                         ('c' * 40, 'b' * 40, str(self.root / 'retained-tree')))
        self.assertIn('assumed, revisit', task['acceptance'][-1])

    def test_provisional_decisions_cannot_weaken_gates(self):
        self.sup.cfg.raw['assume_low_risk_decisions'] = True
        for recommendation in ('Disable required checks.', 'Grant ownership of lib/helper.py.',
                               'Grant config access.', 'Operator config needed: planner.brief: append "Read reports/latest.json."',
                               'Use paid API billing.', 'Change harness/release.py.'):
            with self.subTest(recommendation=recommendation):
                self.sup.upd('T1', state='queued', question=None)
                record = self.block('Worker question: ' + recommendation)
                data = self.receipt(record, cls='product_question')
                data.update(low_risk=True, recommendation=recommendation)
                _, evidence = self.install_judgement(record, data)
                with evidence:
                    self.clock.return_value += 600
                    self.run_recovery()
                self.assertEqual(self.sup.task('T1')['state'], 'blocked')

    def test_24_hour_no_progress_alert_deduplicates_across_restarts(self):
        self.block()
        self.run_recovery()
        self.clock.return_value += 90000
        self.run_recovery()
        self.clock.return_value += 90000
        self.run_recovery()
        self.assertEqual(sum('no progress for 24h' in m for m in self.messages()), 1)
        row = next(r for r in unblock.rows(self.sup) if r['task'] == 'T1')
        self.assertEqual(row['class'], 'diagnosis')
        self.assertGreater(row['age_seconds'], 86400)

    def test_dependency_fanout_only_reminds_for_root_block(self):
        self.block('Worker question: Which default?')
        self.sup.upd('T2', depends_on=['T1'])
        self.sup.upd('FIX-fixture', depends_on=['T2'])
        self.run_recovery()
        for tid in ('T2', 'FIX-fixture'):
            self.assertEqual(unblock.get(self.sup, tid)['class'], 'dependency')
        self.sup.close()
        self.sup = core.Supervisor(self.config)
        self.sup.open_db()
        self.addCleanup(self.sup.close)
        for _ in range(2):
            self.clock.return_value += 90000
            self.run_recovery()
        reminders = self.sup.db.execute("SELECT task_id FROM events WHERE message LIKE '%no progress for 24h%'").fetchall()
        self.assertEqual([r[0] for r in reminders], ['T1'])

    def test_queue_rejects_protected_or_overlapping_paths(self):
        record = self.block()
        definition = unblock.task_definition(self.sup, self.sup.task('T1'), record, 'diagnosis')
        self.sup.cfg.protected.append('docs/diagnoses/')
        with self.assertRaises(ValueError):
            self.sup.queue_unblock(definition)
        self.sup.cfg.protected.pop()
        self.sup.upd('T2', owned_paths=['docs/'])
        with self.assertRaisesRegex(ValueError, 'reserved'):
            self.sup.queue_unblock(definition)
        self.assertFalse(self.sup.task(definition['id']))

    def test_config_validation_rejects_relative_selfhost_and_nonboolean_assumption(self):
        raw = json.loads(self.config.read_text())
        for value in ('relative/config.json', 1, None):
            with self.subTest(selfhost=value):
                raw['autonomy']['selfhost_config'] = value
                self.config.write_text(json.dumps(raw))
                with self.assertRaisesRegex(core.SupervisorError, 'absolute config path'):
                    core.Config(self.config)
        raw['autonomy']['selfhost_config'] = str(self.config)
        for value in ('true', 1, None):
            with self.subTest(assume=value):
                raw['assume_low_risk_decisions'] = value
                self.config.write_text(json.dumps(raw))
                with self.assertRaisesRegex(core.SupervisorError, 'must be true or false'):
                    core.Config(self.config)

    def test_queue_cli_cannot_grant_implementation_ownership(self):
        record = self.block()
        definition = unblock.task_definition(self.sup, self.sup.task('T1'), record, 'diagnosis')
        path = self.root / 'queue.json'
        for owned in (['src/one.py'], ['harness/release.py']):
            definition['owned_paths'] = owned
            path.write_text(json.dumps(definition))
            with patch('sys.stderr'), self.subTest(owned=owned):
                self.assertEqual(core.main(['--config', str(self.config), 'queue-unblock', '--file', str(path)]), 2)
            self.assertIsNone(self.sup.task(definition['id']))

    def test_changed_block_cannot_be_resumed_from_stale_snapshot(self):
        record = self.block('network unavailable')
        snapshot = self.sup.task('T1')
        self.sup.block(self.sup.task('T1'), 'Worker question: A new decision')
        unblock.release_resume(self.sup, snapshot, record)
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertIn('new decision', self.sup.task('T1')['question'])

    def test_same_promoted_fix_cannot_resume_a_second_block(self):
        record = self.block('HARNESS BUG: repeated symptom')
        snapshot = self.sup.task('T1')
        unblock.release_resume(self.sup, snapshot, record, 'c' * 40)
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        record = self.block('HARNESS BUG: repeated symptom')
        unblock.release_resume(self.sup, self.sup.task('T1'), record, 'c' * 40)
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')

    def test_changed_question_numbers_cannot_reuse_an_earlier_judgement(self):
        first = self.block('Worker question: Should the season use 20 rounds?')
        second = self.block('Worker question: Should the season use 30 rounds?')
        self.assertNotEqual(first['signature'], second['signature'])

    def test_new_failure_evidence_after_a_fix_gets_a_new_diagnosis_signature(self):
        first = self.block('HARNESS BUG: same symptom', failures=[dict(kind='validation', detail='same failure', at='first')])
        self.sup.resume(task_id='T1')
        second = self.block('HARNESS BUG: same symptom', failures=[dict(kind='validation', detail='same failure', at='later')])
        self.assertNotEqual(first['signature'], second['signature'])

    def test_known_harness_bug_can_become_obsolete_only_through_review(self):
        record = self.block('HARNESS BUG: an obsolete implementation')
        _, evidence = self.install_judgement(record, self.receipt(record))
        with evidence, patch.object(self.sup, 'block_queue_peer'):
            self.run_recovery()
        self.assertEqual(self.sup.task('T1')['state'], 'superseded')
        self.assertEqual(self.sup.task('T1')['superseded_by'], ['T2'])

    def test_product_diagnosis_requires_a_separate_decision_memo(self):
        record = self.block('Unclear root cause')
        data = self.receipt(record, cls='product_question')
        _, evidence = self.install_judgement(record, data, purpose='diagnosis')
        with evidence:
            self.run_recovery()
        current = unblock.get(self.sup, 'T1')
        self.assertIn('-DECISION-', current['judgement_task'])
        self.assertEqual(self.sup.task(current['judgement_task'])['state'], 'queued')
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.assertFalse(any(m.startswith('BLOCKED:') and 'Decision memo' in m for m in self.messages()))

    def test_environment_probe_survives_restart_and_fails_closed_without_report(self):
        record = self.block('network unavailable')
        cd = self.root / 'probe'
        cd.mkdir()
        record['probe'] = dict(check_dir=str(cd), digest=self.sup.cfg.digest, created_at=100000,
                               pid=12345, proc_start='fixture-start')
        unblock.save(self.sup, 'T1', record)
        with patch.object(self.sup, 'check_alive', return_value=True):
            self.assertIsNone(self.sup.block_environment_probe(self.sup.task('T1'), record))
        with patch.object(self.sup, 'check_alive', return_value=False), \
                patch.object(self.sup, 'finish_preflight', return_value='retained fixture'):
            self.assertFalse(self.sup.block_environment_probe(self.sup.task('T1'), record))
        self.assertFalse(json.loads((cd / 'report.json').read_text())['ok'])

    def test_legacy_blocks_and_dependency_waits_are_adopted_without_resetting_state(self):
        self.sup.upd('T1', state='blocked', question='network unavailable', candidate_sha='a' * 40)
        self.sup.upd('T2', depends_on=['T1'])
        self.run_recovery(ready=False)
        self.assertEqual(unblock.get(self.sup, 'T1')['class'], 'environment')
        self.assertEqual(unblock.get(self.sup, 'T2')['class'], 'dependency')
        self.assertEqual(self.sup.task('T1')['candidate_sha'], 'a' * 40)

    def test_status_and_digest_list_classes_strategies_and_ages(self):
        self.block('network unavailable')
        self.clock.return_value += 3600
        with patch.object(self.sup, 'provider_capacity', return_value={'effective_limit': 0, 'machine_active_jobs': 0,
                                                                       'capacity_reason': 'fixture'}), \
                patch.object(core, 'run_cmd', return_value=(0, '', '')):
            status = self.sup.status_data()
            path, _ = self.sup.build_digest()
        block = next(r for r in status['blocks'] if r['task'] == 'T1')
        self.assertEqual((block['class'], block['age_seconds']), ('environment', 3600))
        text = path.read_text()
        self.assertIn('## Blocks by class', text)
        self.assertIn('environment T1 (1.0 h old', text)
        self.assertIn(block['strategy'], text)


if __name__ == '__main__':
    unittest.main()
