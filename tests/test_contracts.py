import ast
import copy
import importlib.util
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS = Path(__file__).resolve().parents[1] / 'harness'
sys.path.insert(0, str(HARNESS))
import autopilot as core
import continuous
import dashboard
import heartbeat
import journal
import ops

FIXTURES = Path(__file__).with_name('fixtures') / 'messages'
PREFIXES = ('Worker question', 'Answer with:', 'HARNESS BUG:', 'BLOCKED:', 'DONE:', 'PLAYTEST:', 'HEALTH:',
            'worker question auto-answered', 'operator block', 'DIGEST:', 'DIRECTION:', 'Recommendation:',
            'Owned paths needed:', 'Operator config needed:', 'Reached max review attempts',
            'No valid independent review', 'Review requested revisions', 'Review did not converge', 'Integration ')


def direct_matches(source, filename):
    tree = ast.parse(source)
    regex_names = {'compile', 'match', 'fullmatch', 'search', 'findall', 'finditer', 'split', 'sub'}
    regex_names.update(alias.asname or alias.name for node in ast.walk(tree)
                       if isinstance(node, ast.ImportFrom) and node.module == 're' for alias in node.names)

    def scope_bindings(scope, inherited):
        bindings, local = dict(inherited), {}

        def collect(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                return
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        local.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
                local.setdefault(node.target.id, []).append(node.value)
            elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name):
                local.setdefault(node.target.id, []).append(node.iter)
            for child in ast.iter_child_nodes(node):
                collect(child)

        for statement in scope.body:
            collect(statement)
        bindings.update(local)
        return bindings

    def strings(node, bindings, seen=()):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.Name) and node.id in bindings and node.id not in seen:
            return [value for assigned in bindings[node.id] for value in strings(assigned, bindings, (*seen, node.id))]
        if isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.BinOp)):
            return [value for child in ast.iter_child_nodes(node) for value in strings(child, bindings, seen)]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'compile' and node.args:
            return strings(node.args[0], bindings, seen)
        return []

    def known(node, bindings, regex=False):
        for value in strings(node, bindings):
            if any(prefix.rstrip(':') in value or regex and prefix.lower() in value.lower()
                   for prefix in PREFIXES):
                return True
            if regex and ('R[0-9]' in value or r'R\d' in value):
                return True
        return False

    found = []

    def visit(node, bindings):
        if filename == 'autopilot.py' and isinstance(node, ast.FunctionDef) and node.name == 'parse_supervisor_message':
            return
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings = scope_bindings(node, bindings)
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id if isinstance(node.func, ast.Name) else ''
            if name in ('startswith', 'endswith', 'find', 'rfind', 'index', 'rindex', 'partition', 'rpartition') and any(
                    known(arg, bindings) for arg in node.args):
                found.append(node.lineno)
            if name in regex_names and (node.args and known(node.args[0], bindings, regex=True)
                    or any(keyword.arg == 'pattern' and known(keyword.value, bindings, regex=True) for keyword in node.keywords)
                    or isinstance(node.func, ast.Attribute) and known(node.func.value, bindings, regex=True)):
                found.append(node.lineno)
        if isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn, ast.Eq, ast.NotEq)) for op in node.ops):
            if any(known(value, bindings) for value in (node.left, *node.comparators)):
                found.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, bindings)

    visit(tree, {})
    return sorted(set(found))


class StaticContracts(unittest.TestCase):
    def test_only_the_parser_matches_message_prefixes(self):
        violations = {path.name: direct_matches(path.read_text(), path.name) for path in HARNESS.rglob('*.py')}
        self.assertEqual({name: lines for name, lines in violations.items() if lines}, {})

    def test_static_guard_catches_ad_hoc_consumers(self):
        examples = ["message.startswith('Worker question')", "message.startswith(('BLOCKED:', 'DONE:'))",
                    "'HARNESS BUG:' in message", "message in ('PLAYTEST:', 'HEALTH:')",
                    "re.search(r'(?m)^Worker question', message)", "PATTERN = r'^BLOCKED:'\nre.match(PATTERN, message)",
                    "re.compile(r'worker question auto-answered')", "prefix = 'BLOCKED:'\nmessage.startswith(prefix)",
                    "re.search(r'^worker question', message)", "from re import match as matches\nmatches(r'^DONE:', text)", "re.findall(r'R[0-9]+-F[0-9]+', message)",
                    "any(p in message for p in ('HARNESS BUG:', 'HEALTH:'))",
                    "re.search(pattern=r'^DONE:', string=message)",
                    "m[:8] == 'BLOCKED:'", "m.find('BLOCKED:') == 0", "str.startswith(m, 'BLOCKED:')",
                    "'HARNESS BUG' in m", "re.match('BLOCKED', m)", "m.partition('Worker question:')",
                    "prefix = 'BLOCKED'\nm[:7] == prefix", "str.startswith(m, ('DONE', 'HEALTH'))"]
        for source in examples:
            with self.subTest(source=source):
                self.assertTrue(direct_matches(source, 'consumer.py'))
        self.assertEqual(direct_matches("event('BLOCKED: evidence')", 'producer.py'), [])
        self.assertTrue(direct_matches("def another_parser(s):\n return s.startswith('DONE:')", 'autopilot.py'))


class MessageContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='autopilot-contract-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'project': 'unit', 'base_branch': 'main', 'repo': str(self.root / 'repo'), 'github_repo': 'owner/unit',
            'state_dir': str(self.root / 'state'), 'worktree_root': str(self.root / 'trees'), 'guard': '/bin/true',
            'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'checks': [], 'game_check': None, 'billing': 'subscription-login-only', 'api_fallback': False,
            'protected_paths': ['protected/'], 'mac_notifications': True}))
        (self.root / 'repo').mkdir()
        (self.root / 'tasks.json').write_text(json.dumps([{'id': 'T1', 'title': 'Contract task', 'provider': 'codex',
            'depends_on': [], 'owned_paths': ['src/'], 'acceptance': ['Preserve the message contract.']}]))
        self.env = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'home')})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.sup = continuous.ContinuousSupervisor(self.config)
        self.sup.init()
        self.addCleanup(self.sup.close)

    def corpus(self):
        return [(path.stem, json.loads(path.read_text())) for path in sorted(FIXTURES.glob('*.json'))]

    def test_each_event_and_block_producer_round_trips(self):
        for kind in ('blocked', 'done', 'playtest', 'health', 'harness_bug', 'auto_answered', 'operator_block', 'digest', 'direction'):
            with self.subTest(event=kind):
                text = core.supervisor_event(kind, ' retained evidence')
                self.assertEqual(core.parse_supervisor_message(text)['event'], kind)
        for kind in ('worker_question', 'harness_bug', 'operator_block', 'review_exhaustion', 'integration'):
            with self.subTest(block=kind):
                text = core.block_question(kind, 'retained evidence', 'answer T1 "ANSWER"')
                self.assertEqual(core.parse_supervisor_message(text)['kind'], kind)
                if kind in ('worker_question', 'harness_bug'):
                    self.assertEqual(core.infer_intervention_cause('answer', {'question': text}), kind)
        result = {'question': 'May T1 own lib/?\nRecommendation: add lib/\nOwned paths needed: lib/', 'summary': ''}
        text = self.sup.worker_question_block(self.sup.task('T1'), result)
        parsed = core.parse_supervisor_message(text)
        self.assertEqual(parsed['question'], result['question'])
        self.assertEqual(parsed['answer_command'], self.sup.answer_command('T1', True))
        self.assertEqual(parsed['requested_paths'], ['lib/'])
        self.sup.announce_worker_question('T1', result['question'])
        notice = self.sup.db.execute('SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()[0]
        parsed = core.parse_supervisor_message(notice)
        self.assertEqual((parsed['event'], parsed['kind']), ('blocked', 'worker_question'))
        self.assertEqual(parsed['answer_command'], self.sup.answer_command('T1', True))
        self.assertEqual(core.parse_supervisor_message(core.punch_list_message([{'id': 'R42-F1'}]))['punch_list_ids'], ['R42-F1'])

    def test_notifications_and_operator_blocks_round_trip_actual_producers(self):
        build = {'candidate_sha': 'a' * 40, 'feedback_file': 'docs/FEEDBACK.md'}
        self.assertEqual(core.parse_supervisor_message(core.playtest_message(build, self.root))['event'], 'playtest')
        with patch.object(self.sup, 'build_digest', return_value=(self.root / 'digest.md', '1 done; 2 queued')):
            self.sup.write_digest()
        event = self.sup.db.execute('SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()[0]
        digest = core.parse_supervisor_message(event)
        self.assertEqual((digest['event'], digest['digest_summary'], digest['digest_path']),
                         ('digest', '1 done; 2 queued', str(self.root / 'digest.md')))
        self.sup.operator_task('block', 'T1', 'Wait for the operator.')
        event = self.sup.db.execute('SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(core.parse_supervisor_message(event)['kind'], 'operator_block')
        self.sup.resume(task_id='T1')
        result = {'status': 'blocked', 'question': 'Recommendation: add lib/\nOwned paths needed: lib/',
                  'summary': 'Needs additional owned paths'}
        self.sup.upd('T1', state='blocked', question=self.sup.worker_question_block(self.sup.task('T1'), result),
                     last_build_result=result)
        plan = self.sup.auto_answer_plan(self.sup.task('T1'), result)
        self.assertEqual(plan, {'paths': ['lib/'], 'configs': []})
        self.sup.answer('T1', add_owned=plan['paths'], accept_recommendation=True, automatic=plan)
        event = self.sup.db.execute('SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(core.parse_supervisor_message(event)['event'], 'auto_answered')
        with patch.object(heartbeat.subprocess, 'run') as run:
            heartbeat.notify('Supervisor problem: retained evidence')
        self.assertEqual(run.call_args.args[0][-1], 'Supervisor problem: retained evidence')

    def test_escalated_worker_question_retains_answer_command(self):
        task = self.sup.task('T1')
        question = self.sup.worker_question_block(task, {'question': 'May T1 own lib/?', 'summary': ''})
        text = self.sup.escalated_question(task, {'from': 'codex', 'to': 'claude', 'after': 3}, question)
        parsed = core.parse_supervisor_message(text)
        self.assertEqual(parsed['kind'], 'worker_question')
        self.assertEqual(parsed['answer_command'], self.sup.answer_command('T1', False))
        self.assertTrue(ops.is_worker_question(text))

    def test_heartbeat_reports_dead_supervisor_with_broken_autopilot_import(self):
        (self.root / 'autopilot.py').write_text('raise RuntimeError("broken supervisor import")\n')
        path = self.root / 'heartbeat.py'
        path.write_text((HARNESS / 'heartbeat.py').read_text())
        spec = importlib.util.spec_from_file_location('standalone_heartbeat', path)
        standalone = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(standalone)
        with patch.object(standalone.subprocess, 'run') as run:
            found = standalone.check(self.config, t=1000)
        self.assertEqual(found, ['no supervisor heartbeat has been recorded'])
        self.assertEqual(run.call_args.args[0][-1], 'Supervisor problem: ' + found[0])

    def test_recorded_worker_questions_retain_recommendations_paths_and_commands(self):
        for name, fixture in self.corpus():
            if 'result' not in fixture:
                continue
            with self.subTest(fixture=name):
                stored, notice = (core.parse_supervisor_message(fixture[key]) for key in ('stored_question', 'event'))
                self.assertEqual(stored['kind'], 'worker_question')
                self.assertEqual(notice['kind'], 'worker_question')
                self.assertEqual(stored['question'], fixture['result']['question'])
                self.assertEqual(notice['event'], 'blocked')
                self.assertEqual(stored['recommendation'], notice['recommendation'])
                if name == 'f045-globs':
                    self.assertEqual(stored['requested_paths'], ['data/scenarios/week/*.json',
                        'data/scenarios/week/snapshots/*.json', 'data/scenarios/week/baselines/*.json'])
                    self.assertEqual(stored['recommendation'], 'Grant ownership of the listed weekly-lab JSON paths.')
                    self.assertIn('answer F045 --accept-recommendation', stored['answer_command'])
                elif name == 'h022-add-owned':
                    self.assertIn('--add-owned harness/ops.py', stored['answer_command'])
                    self.assertTrue(stored['recommendation'].startswith('yes. Answer with'))
                else:
                    self.assertTrue(fixture['stored_question'].startswith('Answer with:'))
                    self.assertIn('answer SPLIT-F032-01 "ANSWER"', stored['answer_command'])
                    self.assertIsNone(stored['recommendation'])

    def test_all_text_consumers_use_the_corpus(self):
        for name, fixture in self.corpus():
            worker = 'result' in fixture
            text = fixture['stored_question'] if worker else json.dumps(fixture['review'])
            event = fixture['event'] if worker else text
            with self.subTest(fixture=name):
                self.sup.upd('T1', state='blocked', question=text, last_build_result=fixture.get('result'))
                self.assertEqual(ops.is_worker_question(text), worker)
                for question in (text, event):
                    self.assertEqual(core.infer_intervention_cause('answer', {'question': question}),
                                     'worker_question' if worker else 'other')
                self.assertEqual(self.sup.worker_question(self.sup.task('T1')), fixture['result']['question'] if worker else None)
                if worker:
                    self.assertIsNone(self.sup.auto_answer_plan(self.sup.task('T1'), fixture['result']))
                state = dashboard.read_state(self.sup.db, core.now(), self.root / 'claude')
                self.assertEqual(state['questions'][0]['question'], text)
                self.assertEqual(state['questions'][0]['kind'], 'worker_question' if worker else None)
                before = self.sup.db.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'notice_pending:%'").fetchone()[0]
                self.sup.event('T1', event)
                after = self.sup.db.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'notice_pending:%'").fetchone()[0]
                self.assertEqual(after - before, int(worker))
                sections = [title for title, match in journal.journal_groups() if match(event)]
                self.assertEqual('Blocks' in sections, worker)
                with patch.object(heartbeat.subprocess, 'run') as run:
                    heartbeat.notify(event)
                self.assertEqual(run.call_args.args[0][-1], event[:200])

    def test_answer_command_preserves_recorded_scope_and_requires_a_recommendation(self):
        for name, fixture in self.corpus():
            if 'result' not in fixture:
                continue
            with self.subTest(fixture=name):
                self.sup.upd('T1', state='blocked', question=fixture['stored_question'], last_build_result=fixture['result'],
                             owned_paths=['src/'], acceptance=['Preserve the message contract.'], candidate_sha='a' * 40,
                             base_sha='b' * 40, branch='retained', attempt=2)
                if name == 'split-f032-01':
                    with self.assertRaises(core.SupervisorError):
                        self.sup.answer('T1', accept_recommendation=True)
                    self.sup.answer('T1', 'Keep this task within its current ownership.')
                    paths = ['src/']
                else:
                    explicit = []
                    if name == 'h022-add-owned':
                        args = shlex.split(core.parse_supervisor_message(fixture['stored_question'])['answer_command'])
                        explicit = [args[i + 1] for i, arg in enumerate(args) if arg == '--add-owned']
                    self.sup.answer('T1', add_owned=explicit, accept_recommendation=True)
                    paths = ['src/', 'data/scenarios/week/', 'data/scenarios/week/snapshots/', 'data/scenarios/week/baselines/'] if name == 'f045-globs' else ['src/', 'harness/ops.py', 'harness/continuous.py', 'tests/test_ops.py', 'tests/test_continuous.py']
                task = self.sup.task('T1')
                self.assertEqual(task['owned_paths'], paths)
                self.assertEqual((task['state'], task['candidate_sha'], task['base_sha'], task['branch']),
                                 ('queued', 'a' * 40, 'b' * 40, 'retained'))
                self.assertEqual(len(task['acceptance']), 2)

    def test_recorded_review_omissions_remain_open_in_the_review_consumer(self):
        fixture = json.loads((FIXTURES / 'f003-omitted-punch-list.json').read_text())
        prior, review = fixture['prior'], fixture['review']
        parsed = core.parse_supervisor_message(core.punch_list_message(prior))
        self.assertEqual(parsed['punch_list_ids'], [f['id'] for f in prior])
        self.assertEqual(core.parse_supervisor_message(json.dumps(review))['punch_list_ids'], [])
        task = self.sup.task('T1')
        verdict, findings, punch, counts, demotions = self.sup.assess_review(task,
            {'id': 333, 'candidate_sha': review['reviewed_sha'], 'worktree': str(self.root)}, copy.deepcopy(review),
            {'prior': prior, 'last_sha': 'b' * 40})
        by_id = {f['id']: f for f in punch}
        self.assertTrue(all(by_id[f['id']]['status'] == 'unresolved' for f in prior))
        self.assertTrue(all(by_id[f['id']]['evidence'] == 'not reported by this review; kept open' for f in prior))
        self.assertEqual(counts['unresolved'], len(prior))
        omission = self.sup.db.execute('SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(core.parse_supervisor_message(omission)['punch_list_ids'], sorted(parsed['punch_list_ids'])[:20])

    def test_unknown_and_quoted_prefixes_do_not_become_worker_questions(self):
        for text in ('', 'A Worker question may be needed.', 'Recommendation: answer the Worker question',
                     'Answer with: something\nThis is an ordinary block.', 'Worker questionnaire: choose'):
            with self.subTest(text=text):
                self.assertNotEqual(core.parse_supervisor_message(text)['kind'], 'worker_question')
        question = 'Recommendation: add lib/\nOwned paths needed: lib/\nOperator config needed: planner.brief: append "Read reports/latest.json."'
        parsed = core.parse_supervisor_message(core.block_question('worker_question', question, 'answer T1'))
        self.assertEqual(parsed['config_requests'], [('planner.brief', 'append "Read reports/latest.json."')])
        self.assertEqual(parsed['requested_paths'], ['lib/'])


if __name__ == '__main__':
    unittest.main()
