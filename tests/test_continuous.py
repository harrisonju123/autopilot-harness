import contextlib
import io
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'harness'))
import continuous


def assignment(tid='M0001-01'):
    return {'id': tid, 'title': 'Implement a useful football behavior', 'provider': 'codex',
            'depends_on': [], 'owned_paths': ['packages/engine/'],
            'acceptance': ['Demonstrate a reproducible football behavior with controlled inputs.']}


PLANNER = {
    'milestones': ['match-laboratory', 'team-season'],
    'allowed_roots': ['apps/web/', 'packages/engine/', 'docs/playtests/'],
    'allowed_files': ['package.json'],
    'brief': 'Propose the next bounded milestone from verified evidence.',
    'verification': 'Include rendered verification on UI assignments.',
    'plan_title': 'Plan the next bounded milestone',
}
BUNDLE = {'source': 'apps/web/dist', 'playtest_paths': ['apps/web/', 'docs/playtests/']}


def plan(*tasks):
    return {'milestone': 'match-laboratory', 'evidence': 'The previous engine contract milestone is implemented and checked.',
            'outcome': 'A complete watchable football interaction with a reproducible seed.',
            'tasks': list(tasks) or [assignment()]}


class PlanTests(unittest.TestCase):
    def validate(self, value, existing=(), policy=None):
        return continuous.validate_plan(value, list(existing), {'codex': {}, 'claude': {}},
                                        ['tools/continuous.py', 'docs/PRODUCT.md'], 1,
                                        continuous.PlannerPolicy(policy or PLANNER))

    def test_goals_require_an_exact_goal_and_bounded_demo(self):
        policy = dict(PLANNER, goals=['Watch a match', 'Play a season'])
        value = dict(plan(), goal='Watch a match', demo='Run the match viewer and watch a seeded match.')
        self.assertEqual(self.validate(value, policy=policy), value['tasks'])
        for field in ('goal', 'demo'):
            missing = dict(value)
            del missing[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                self.validate(missing, policy=policy)
        for field, bad in [('goal', 'watch a match'), ('goal', []), ('demo', []),
                           ('demo', 'x' * 19), ('demo', 'x' * 2001)]:
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                self.validate(dict(value, **{field: bad}), policy=policy)
        for length in (20, 2000):
            self.validate(dict(value, demo='x' * length), policy=policy)

    def test_goals_config_rejects_unusable_lists(self):
        for goals in (None, [], 'Watch a match', [''], ['   '], [123]):
            with self.subTest(goals=goals), self.assertRaises(continuous.core.SupervisorError):
                continuous.PlannerPolicy(dict(PLANNER, goals=goals))

    def test_legacy_plan_without_goals_validates_unchanged(self):
        value = plan()
        self.assertEqual(self.validate(value), value['tasks'])

    def test_career_contract_ownership_is_reserved_until_owner_is_done(self):
        policy = dict(PLANNER, allowed_roots=['packages/contracts/'])
        task = dict(assignment(), owned_paths=['packages/contracts/src/career.ts'])
        existing = {'id': 'CAREER', 'state': 'queued', 'owned_paths': ['packages/contracts/']}
        with self.assertRaisesRegex(ValueError, 'CAREER'):
            self.validate(plan(task), [existing], policy)
        existing['state'] = 'done'
        self.assertEqual(self.validate(plan(task), [existing], policy), [task])

    def test_ownership_conflicts_in_both_directions_and_every_unfinished_state(self):
        for state in continuous.core.TASK_STATES:
            if state == 'done':
                continue
            for planned, owned in [('packages/engine/src/game.py', 'packages/engine/'),
                                   ('packages/engine/', 'packages/engine/src/game.py'),
                                   ('packages/engine/src/game.py', 'packages/engine/src/game.py'),
                                   ('packages/engine/./src/game.py', 'packages/engine//src/')]:
                existing = {'id': 'OWNER', 'state': state, 'owned_paths': [owned]}
                with self.subTest(state=state, planned=planned, owned=owned), self.assertRaisesRegex(ValueError, 'OWNER'):
                    self.validate(plan(dict(assignment(), owned_paths=[planned])), [existing])
        existing = {'id': 'OWNER', 'state': 'queued', 'owned_paths': ['packages/engine/src/career/']}
        self.validate(plan(dict(assignment(), owned_paths=['packages/engine/src/career-extra/game.py'])), [existing])

    def test_no_infrastructure_or_parent_ownership(self):
        for path in ['tools/continuous.py', 'docs/', '../elsewhere', '/tmp/elsewhere', 'packages/']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                task = assignment(); task['owned_paths'] = [path]; self.validate(plan(task))

    def test_no_unknown_or_blocked_dependency(self):
        task = assignment(); task['depends_on'] = ['OLD']
        for existing in [[], [{'id': 'OLD', 'state': 'blocked'}]]:
            with self.subTest(existing=existing), self.assertRaises(ValueError):
                self.validate(plan(task), existing)

    def test_cycles_rejected(self):
        a, b = assignment(), assignment('M0001-02')
        a['depends_on'] = [b['id']]; b['depends_on'] = [a['id']]
        with self.assertRaises(ValueError): self.validate(plan(a, b))

    def test_no_reused_or_malformed_ids(self):
        for tid in ['../escape', 'F001', 'M0002-01']:
            with self.subTest(tid=tid), self.assertRaises(ValueError): self.validate(plan(assignment(tid)))
        with self.assertRaises(ValueError): self.validate(plan(), [{'id': 'M0001-01', 'state': 'done'}])

    def test_wrong_scalar_types_rejected(self):
        for field in ['milestone', 'evidence', 'outcome']:
            bad = plan(); bad[field] = []
            with self.subTest(field=field), self.assertRaises(ValueError): self.validate(bad)
        bad = assignment(); bad['provider'] = []
        with self.assertRaises(ValueError): self.validate(plan(bad))


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='football-planning-test-')
        root = Path(self.tmp.name)
        self.config = root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'test', 'repo': str(root / 'repo'), 'github_repo': 'owner/test', 'base_branch': 'main',
            'worktree_root': str(root / 'trees'), 'state_dir': str(root / 'state'), 'guard': '/bin/true',
            'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'max_active_per_provider': 1, 'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False,
            'protected_paths': ['tools/continuous.py', 'docs/PRODUCT.md'],
            'planner': PLANNER, 'bundle': BUNDLE,
        }))
        first = assignment('F001'); first['depends_on'] = []
        (root / 'tasks.json').write_text(json.dumps([first]))
        self.sup = continuous.ContinuousSupervisor(self.config); self.sup.init()

    def tearDown(self):
        self.sup.db.close(); self.tmp.cleanup()

    def test_check_maintenance_routes_to_one_runnable_project_repair_without_direction_merge(self):
        self.sup.cfg.checks = [['python3', '-m', 'unittest']]
        context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': self.sup.cfg.checks[0],
                   'checks': ['/checks/failed', '/checks/base'], 'environment': {},
                   'evidence': [{'tail': 'FAIL: test_clock (clock.Timer)', 'rc': 1}]}
        row = {'id': 1, 'kind': 'carry', 'task_id': 'F001'}
        self.sup.record_check_attribution(row, context, 'base_broken')
        self.assertTrue(self.sup.check_dispatch_paused(self.sup.task('F001')))
        with patch.object(continuous.intake, 'scan_inbox'):
            self.sup.intake_directions()
            self.sup.intake_directions()
        repairs = [task for task in self.sup.tasks() if task['id'].startswith('CHECK-MAIN-')]
        self.assertEqual(len(repairs), 1)
        repair = repairs[0]
        self.assertFalse(self.sup.check_dispatch_paused(repair))
        self.assertIn(repair['id'], [t['id'] for t in self.sup.build_candidates(repair['provider'])])
        self.assertNotIn('F001', [t['id'] for t in self.sup.build_candidates('codex')])
        self.assertIsNone(self.sup.task('DIR-0001'))
        self.assertIn('/checks/base', '\n'.join(repair['acceptance']))
        self.assertEqual(self.sup.check_commands(self.sup.cfg.repo), [context['command']])
        for cid in (2, 3):
            self.sup.record_check_attribution(dict(row, id=cid), context, 'flaky')
        with patch.object(continuous.intake, 'scan_inbox'):
            self.sup.intake_directions()
        self.assertEqual(len([t for t in self.sup.tasks() if t['id'].startswith('CHECK-FLAKY-')]), 1)

    def test_same_failure_with_shifted_output_window_keeps_one_signature(self):
        failing = ('\n\u2716 failing tests:\n\ntest at packages/data/test/rules-import.test.mjs:10:1\n'
                   '\u2716 rule import pins captures (%s)\n  AssertionError: 1 !== 0\n')
        tails = ['ancelled 0\n\u2139 duration_ms 135429.9' + failing % '159.57425ms',
                 'pass 903\n\u2139 fail 1\n\u2139 duration_ms 102043.6' + failing % '89.698833ms']
        quiet = ['ncelled 0\nError: build exploded at step 3\n', 'uites 0\nError: build exploded at step 3\n']
        for index, tail in enumerate(tails + quiet, 1):
            context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': ['npm', 'run', 'check'],
                       'checks': ['/checks/%d' % index], 'environment': {}, 'evidence': [{'tail': tail, 'rc': 1}]}
            self.sup.record_check_attribution({'id': index, 'kind': 'carry', 'task_id': 'F001'}, context, 'base_broken')
        self.assertEqual(len(self.sup.check_ledger('broken_check:')), 2)

    def test_check_repair_routing_preserves_requests_and_dedupes_protected_ownership_error(self):
        self.sup.cfg.protected.append('docs/diagnoses/')
        context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': ['node', '--test'],
                   'checks': ['/checks/failed'], 'environment': {}, 'evidence': [{'tail': 'not ok 1 - timer'}]}
        self.sup.record_check_attribution({'id': 1, 'kind': 'carry', 'task_id': 'F001'}, context, 'base_broken')
        with patch.object(continuous.intake, 'scan_inbox'):
            self.sup.intake_directions()
            self.sup.intake_directions()
        row = self.sup.db.execute('SELECT state,task_id FROM directions').fetchone()
        self.assertEqual(tuple(row), ('received', None))
        self.assertIsNone(self.sup.task('DIR-0001'))
        self.assertIsNotNone(self.sup.setting('check_repair_question'))
        errors = self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'BLOCKED: check repair routing%'").fetchone()[0]
        self.assertEqual(errors, 1)

    def add_task(self, tid, provider='codex', depends_on=()):
        task = assignment(tid)
        task.update(provider=provider, depends_on=list(depends_on))
        self.sup.db.execute(
            'INSERT INTO tasks(id,ord,title,provider,depends_on,owned_paths,acceptance,state) VALUES (?,?,?,?,?,?,?,?)',
            (tid, len(self.sup.tasks()) + 1, task['title'], provider, json.dumps(task['depends_on']),
             json.dumps(task['owned_paths']), json.dumps(task['acceptance']), 'queued'))
        self.sup.db.commit()

    def import_plan(self, value=None, tid='PLAN-0001'):
        sha = 'a' * 40
        self.sup.upd(tid, state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        with patch.object(self.sup, 'fetch', return_value='b' * 40), \
                patch.object(self.sup, 'git', return_value=json.dumps(value or plan())):
            self.sup.import_reviewed_plans()

    def test_planner_reads_memory_and_last_seven_journals_without_counting_curation_as_progress(self):
        continuous.core.journal.queue_daily(self.sup, '2026-11-30')
        self.assertEqual(len(self.sup.planning_backlog(self.sup.tasks())), 1)
        self.sup.upd('MEMORY-2026-11-29', state='done')
        self.sup.set_setting('planning_question', 'Two milestone plans without progress')
        self.sup.set_setting('planner_last_progress', '0')
        with patch.object(continuous.core.journal, 'spec', side_effect=AssertionError('snapshot parsed to count progress')):
            self.assertEqual(len(self.sup.planning_backlog(self.sup.tasks())), 1)
            self.sup.clear_resolved_planning_question()
        self.assertIsNotNone(self.sup.setting('planning_question'))
        self.sup.db.execute("DELETE FROM settings WHERE key='planning_question'")
        self.sup.db.commit()
        def git(repo, *args, **kwargs):
            if args[0] == 'ls-tree':
                return 0, '\n'.join('docs/journal/2026-11-%02d.md' % day for day in range(20, 30)), ''
            path = args[-1].split(':', 1)[-1]
            return 0, '# Curated memory\n- Keep verified ownership.' if path == 'docs/MEMORY.md' else 'Journal evidence ' + path, ''
        with patch.object(self.sup, 'git', side_effect=git):
            self.sup.maybe_plan()
            task = self.sup.task('PLAN-0001')
            prompt = self.sup.build_prompt(task)
        self.assertIn('Keep verified ownership.', prompt)
        self.assertNotIn('Journal evidence docs/journal/2026-11-22.md', prompt)
        self.assertEqual(prompt.count('Journal evidence docs/journal/'), 7)
        self.assertIn('Journal evidence docs/journal/2026-11-23.md', prompt)
        self.assertIn('Journal evidence docs/journal/2026-11-29.md', prompt)

    def split_fixture(self):
        sha, base = 'a' * 40, 'b' * 40
        self.sup.upd('F001', candidate_sha=sha, base_sha=base)
        with self.sup.tx(immediate=True):
            self.sup.queue_split(self.sup.task('F001'))
        first = assignment('SPLIT-F001-01')
        second = assignment('SPLIT-F001-02')
        first['owned_paths'] = ['packages/engine/a.py']
        second['owned_paths'] = ['packages/engine/b.py']
        return self.sup.task('SPLIT-F001'), {'tasks': [first, second]}

    def test_split_plan_import_is_atomic_pinned_disjoint_and_keeps_dependency_gate(self):
        task, value = self.split_fixture()
        self.sup.upd(task['id'], state='done', candidate_sha='c' * 40, reviewed_sha='c' * 40, approved_sha='c' * 40)
        changed = ['packages/engine/a.py', 'packages/engine/b.py']
        with patch.object(self.sup, 'fetch', return_value='d' * 40), \
                patch.object(self.sup, 'git', return_value=json.dumps(value)), \
                patch.object(self.sup, 'split_changed_paths', return_value=changed):
            self.sup.import_split_plans()
            self.sup.import_split_plans()
        source = self.sup.task('F001')
        self.assertEqual(source['superseded_by'], ['SPLIT-F001-01', 'SPLIT-F001-02'])
        self.assertFalse(self.sup.dependency_done(source, set()))
        for tid in source['superseded_by']:
            child = self.sup.task(tid)
            self.assertEqual(child['candidate_dependency'], {'task': 'F001', 'sha': 'a' * 40, 'base': 'b' * 40})
            self.assertTrue(self.sup.deps_done(child))
            self.sup.upd(tid, state='done')
        self.assertTrue(self.sup.dependency_done(self.sup.task('F001'), set()))
        self.assertEqual(len(self.sup.tasks()), 4)

    def test_split_validation_rejects_overlap_uncovered_changes_and_new_queue_conflicts(self):
        task, value = self.split_fixture()
        changed = ['packages/engine/a.py', 'packages/engine/b.py']
        self.sup.validate_split(task, value, self.sup.tasks(), changed)
        value['tasks'][1]['owned_paths'] = ['packages/engine/']
        with self.assertRaisesRegex(ValueError, 'overlaps'):
            self.sup.validate_split(task, value, self.sup.tasks(), changed)
        value['tasks'][1]['owned_paths'] = ['packages/engine/c.py']
        with self.assertRaisesRegex(ValueError, 'cover every'):
            self.sup.validate_split(task, value, self.sup.tasks(), changed)
        value['tasks'][1]['owned_paths'] = ['packages/engine/b.py']
        self.add_task('LATE')
        with self.assertRaisesRegex(ValueError, 'overlaps LATE'):
            self.sup.validate_split(task, value, self.sup.tasks(), changed)

    def test_rejected_split_import_preserves_source_and_imports_no_children(self):
        task, value = self.split_fixture()
        self.sup.upd(task['id'], state='done', candidate_sha='c' * 40, reviewed_sha='c' * 40, approved_sha='c' * 40)
        value['tasks'][1]['owned_paths'] = ['packages/engine/']
        with patch.object(self.sup, 'fetch', return_value='d' * 40), \
                patch.object(self.sup, 'git', return_value=json.dumps(value)), \
                patch.object(self.sup, 'split_changed_paths', return_value=['packages/engine/a.py']):
            self.sup.import_split_plans()
        self.assertEqual(self.sup.setting('imported:' + task['id']), 'rejected')
        self.assertEqual(self.sup.task('F001')['superseded_by'], [])
        self.assertIsNone(self.sup.task('SPLIT-F001-01'))
        self.assertIsNotNone(self.sup.task('F001')['candidate_sha'])

    def test_transferred_split_ownership_remains_reserved_by_children_until_done(self):
        source = {'id': 'OLD', 'state': 'superseded', 'candidate_sha': 'a' * 40,
                  'owned_paths': ['packages/engine/'], 'superseded_by': ['CHILD']}
        child = {'id': 'CHILD', 'state': 'queued', 'owned_paths': ['packages/engine/a.py'],
                 'candidate_dependency': {'task': 'OLD', 'sha': 'a' * 40}}
        planned = plan(dict(assignment(), owned_paths=['packages/engine/a.py']))
        policy = continuous.PlannerPolicy(PLANNER)
        with self.assertRaisesRegex(ValueError, 'CHILD'):
            continuous.validate_plan(planned, [source, child], self.sup.cfg.providers, [], 1, policy)
        child['state'] = 'done'
        self.assertEqual(continuous.validate_plan(planned, [source, child], self.sup.cfg.providers, [], 1, policy), planned['tasks'])

    def test_planning_uses_idle_provider_while_other_provider_builds(self):
        self.sup.upd('F001', state='building')
        with patch.object(self.sup, 'live_jobs', side_effect=lambda provider=None: [{'provider': 'codex'}] if provider in (None, 'codex') else []):
            self.sup.maybe_plan()
            self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0001')['provider'], 'claude')
        self.assertEqual(len(self.sup.tasks()), 2)

    def test_planning_can_use_spare_capacity_of_a_running_provider(self):
        self.sup.upd('F001', state='building')
        for limit in (2, 0):
            with self.subTest(limit=limit), patch.object(self.sup, 'live_jobs', return_value=[{'provider': 'codex'}]):
                self.sup.cfg.max_active = limit
                self.assertIn('codex', self.sup.planning_providers()[0])
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0001')['provider'], 'codex')

    def test_planner_prompt_lists_open_feedback_with_harrison_first(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.assertFalse([a for a in self.sup.task('PLAN-0001')['acceptance'] if 'feedback inbox' in a])
        self.sup.upd('PLAN-0001', state='superseded')
        continuous.feedback.ensure_schema(self.sup.db)
        for key, source, severity, state in (('b', 'balance', 'critical', 'proposed'), ('h', 'harrison', 'low', 'proposed'),
                                             ('d', 'limitation', 'low', 'dismissed')):
            self.sup.db.execute('INSERT INTO feedback_items(key,source,severity,title,evidence,first_seen,last_seen,state) '
                                'VALUES (?,?,?,?,?,?,?,?)', (key, source, severity, 'Item ' + key, 'e', 1.0, 1.0, state))
        self.sup.db.commit()
        self.sup.maybe_plan()
        inbox = [a for a in self.sup.task('PLAN-0002')['acceptance'] if a.startswith('Top open feedback inbox items')]
        self.assertEqual(len(inbox), 1)
        self.assertEqual([i['source'] for i in json.loads(inbox[0].split(': ', 1)[1])], ['harrison', 'balance'])

    def test_reviewed_feedback_proposals_import_once_or_reject(self):
        self.sup.upd('F001', state='done')
        sha = 'a' * 40
        for tid in ('FBR-0123456789', 'FBR-abcdefabcd'):
            self.add_task(tid)
            self.sup.upd(tid, state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        good = {'summary': 'The engine never punts on long fourth downs.', 'tasks': [assignment('FBR-0123456789-01')]}
        bad = {'summary': 'The engine never punts on long fourth downs.', 'tasks': [assignment('M0009-01')]}

        def show(repo, cmd, ref):
            return json.dumps(good if 'FBR-0123456789' in ref else bad)
        with patch.object(self.sup, 'fetch', return_value='b' * 40), patch.object(self.sup, 'git', side_effect=show):
            self.sup.import_feedback_proposals()
            self.sup.import_feedback_proposals()
        self.assertEqual(self.sup.task('FBR-0123456789-01')['state'], 'queued')
        self.assertEqual(self.sup.setting('imported:FBR-0123456789'), 'yes')
        self.assertEqual(self.sup.setting('imported:FBR-abcdefabcd'), 'rejected')
        self.assertIsNone(self.sup.task('M0009-01'))

    def test_backlog_and_provider_cooldowns_hold_planning(self):
        for tid in ('F002', 'F003', 'F004'):
            self.add_task(tid)
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0001'))
        self.assertIn('4 implementation tasks', self.sup.planner_status()['reason'])
        self.sup.upd('F004', state='done')
        self.sup.db.execute('UPDATE providers SET cooldown_until=?', (continuous.core.now() + 3600,))
        self.sup.db.commit()
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0001'))
        self.assertIn('cooling down', self.sup.planner_status()['reason'])
        self.sup.db.execute("UPDATE providers SET cooldown_until=0 WHERE name='claude'")
        self.sup.db.commit()
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0001')['provider'], 'claude')

    def test_review_and_later_implementation_precede_queued_plan(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.add_task('F002')
        with patch.object(self.sup, 'verify_login', return_value=(True, 'ok')), \
                patch.object(self.sup, 'launch_build') as build, patch.object(self.sup, 'launch_review') as review:
            self.sup.dispatch()
            self.assertEqual(build.call_args.args[0]['id'], 'F002')
            review.assert_not_called()
            build.reset_mock()
            self.sup.upd('F002', state='review_pending', provider='claude')
            self.sup.dispatch()
            build.assert_not_called()
            self.assertEqual(review.call_args.args[0]['id'], 'F002')
            self.assertEqual(review.call_args.args[1], 'codex')

    def test_record_task_leads_higher_score_work_and_plan_trails_it(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.add_task('F002')
        self.add_task('F003', depends_on=['F002'])
        self.add_task('DIR-0001')
        self.assertEqual(self.sup.ready_work('codex', continuous.core.now()), ['DIR-0001', 'F002', 'PLAN-0001'])

    def test_queued_plan_waits_when_new_work_fills_queue(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        for tid in ('F002', 'F003', 'F004', 'F005'):
            self.add_task(tid)
        self.assertNotIn('PLAN-0001', [t['id'] for t in self.sup.build_candidates('codex')])
        self.assertEqual(self.sup.planner_status()['state'], 'waiting')
        self.assertNotIn('PLAN-0001', self.sup.ready_work('codex', continuous.core.now()))
        self.sup.maybe_plan()
        self.assertEqual(len(self.sup.tasks()), 6)

    def test_imported_batch_must_progress_before_another_plan(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.import_plan()
        self.assertEqual(self.sup.planner_status()['state'], 'imported')
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0002'))
        self.sup.upd('M0001-01', state='done')
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0002')['state'], 'queued')

    def test_plan_import_warns_about_file_serialization_and_mixed_ui_engine_work(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        value = plan()
        mixed = assignment()
        mixed['owned_paths'] = ['apps/web/', 'packages/engine/']
        ui = assignment('M0001-02')
        ui.update(owned_paths=['apps/web/screens/'], depends_on=[mixed['id']])
        value['tasks'] = [mixed, ui]
        self.import_plan(value)
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'yes')
        self.assertEqual(self.sup.task(ui['id'])['depends_on'], [mixed['id']])
        warnings = [e['message'] for e in self.sup.status_data()['events'] if 'DEPENDENCY LINT:' in e['message']]
        self.assertTrue(any('overlapping owned paths' in message for message in warnings))
        self.assertTrue(any('mixes UI and engine' in message for message in warnings))

    def test_spare_provider_prioritizes_flexible_implementation_before_planning(self):
        with patch.object(self.sup, 'provider_has_capacity', side_effect=lambda p: p == 'claude'):
            self.assertIn('F001', self.sup.ready_work('claude', continuous.core.now()))
            self.assertNotIn('claude', self.sup.planning_providers()[0])
            self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0001'))

    def test_superseded_work_does_not_fill_the_planning_buffer(self):
        self.add_task('F002')
        self.sup.operator_task('supersede', 'F001', 'new scope', ['F002'])
        self.assertEqual([t['id'] for t in self.sup.planning_backlog(self.sup.tasks())], ['F002'])
        self.sup.maybe_plan()
        self.sup.operator_task('supersede', 'PLAN-0001', 'new planning scope', ['F002'])
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0002')['state'], 'queued')
        self.sup.upd('F002', state='blocked')
        self.add_task('F003', depends_on=['F001'])
        self.assertEqual(self.sup.planner_status()['remaining'], 0)

    def test_blocked_dependency_chains_do_not_prevent_independent_planning(self):
        self.sup.upd('F001', state='blocked')
        previous = 'F001'
        for tid in ('F002', 'F003', 'F004', 'F005'):
            self.add_task(tid, depends_on=[previous])
            previous = tid
        self.assertEqual(self.sup.planner_status()['remaining'], 0)
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0001')['state'], 'queued')

    def test_changed_main_plan_cannot_import_approved_tasks(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        sha = 'a' * 40
        self.sup.upd('PLAN-0001', state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        changed = plan()
        changed['outcome'] = 'Different work introduced after the approved plan was merged.'
        with patch.object(self.sup, 'fetch', return_value='b' * 40), \
                patch.object(self.sup, 'git', side_effect=[json.dumps(plan()), json.dumps(changed)]):
            self.sup.import_reviewed_plans()
        self.assertIsNone(self.sup.task('M0001-01'))
        self.assertEqual(self.sup.planner_status()['state'], 'eligible')
        self.assertIn('differs', self.sup.planner_status()['last_rejection'])

    def test_rejected_import_allows_a_bounded_replacement_plan(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        bad = assignment()
        bad['owned_paths'] = ['tools/continuous.py']
        self.import_plan(plan(bad))
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0002')['state'], 'queued')
        self.sup.upd('PLAN-0002', state='blocked')
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0003'))
        self.assertIsNotNone(self.sup.setting('planning_question'))

    def test_imported_recovery_work_does_not_raise_a_false_stall_question(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.sup.upd('PLAN-0001', state='blocked')
        self.sup.maybe_plan()
        self.import_plan(plan(assignment('M0002-01')), tid='PLAN-0002')
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.setting('planning_question'))
        self.assertEqual(self.sup.planner_status()['state'], 'imported')
        self.assertEqual(self.sup.ready_work('codex', continuous.core.now()), ['M0002-01'])

    def test_two_round_budget_holds_planning_while_background_work_continues(self):
        self.sup.upd('F001', state='building')
        for sequence in (1, 2):
            self.sup.maybe_plan()
            self.sup.upd('PLAN-%04d' % sequence, state='blocked')
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0003'))
        self.assertEqual(self.sup.planner_status()['state'], 'waiting')
        self.assertIsNone(self.sup.setting('planning_question'))
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0003')['state'], 'queued')
        self.assertEqual(self.sup.setting('planner_stalled_rounds'), '1')

    def test_planning_context_stays_bounded_and_prioritizes_unfinished_work(self):
        for i in range(50):
            tid = 'OLD-%03d' % i
            self.add_task(tid)
            self.sup.upd(tid, state='blocked', acceptance=['Long old evidence ' * 1000] * 8)
        payload = self.sup.planning_evidence(self.sup.tasks())
        self.assertLessEqual(len(payload), 20000)
        evidence = json.loads(payload)
        self.assertGreater(evidence['omitted_tasks'], 0)
        self.assertEqual(evidence['tasks'][0]['id'], 'F001')

    def test_main_fetch_failure_retries_without_rejecting_or_importing(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        sha = 'a' * 40
        self.sup.upd('PLAN-0001', state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        with patch.object(self.sup, 'fetch', side_effect=continuous.core.SupervisorError('network unavailable')) as fetch, \
                patch.object(self.sup, 'git', return_value=json.dumps(plan())):
            self.sup.import_reviewed_plans()
            self.sup.import_reviewed_plans()
            fetch.assert_called_once()
        self.assertIsNone(self.sup.setting('imported:PLAN-0001'))
        self.assertIsNone(self.sup.task('M0001-01'))
        self.assertIn('import retry', self.sup.planner_status()['reason'])
        self.sup.set_setting('import_retry:PLAN-0001', '0')
        self.import_plan()
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'yes')

    def test_failed_current_main_read_retries_the_same_approved_plan(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        sha = 'a' * 40
        self.sup.upd('PLAN-0001', state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        with patch.object(self.sup, 'fetch', return_value='b' * 40), \
                patch.object(self.sup, 'git', side_effect=[json.dumps(plan()), continuous.core.SupervisorError('git unavailable')]):
            self.sup.import_reviewed_plans()
        self.assertIsNone(self.sup.setting('imported:PLAN-0001'))
        self.assertIn('import retry', self.sup.planner_status()['reason'])
        self.sup.set_setting('import_retry:PLAN-0001', '0')
        self.import_plan()
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'yes')

    def test_unstarted_plan_can_move_to_an_available_provider(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.sup.db.execute("UPDATE providers SET auth_blocked=1 WHERE name='codex'")
        self.sup.db.commit()
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0001')['provider'], 'claude')
        self.sup.upd('PLAN-0001', attempt=1, build_worktree='/retained/partial-plan')
        self.sup.db.execute("UPDATE providers SET auth_blocked=CASE name WHEN 'claude' THEN 1 ELSE 0 END")
        self.sup.db.commit()
        self.sup.maybe_plan()
        self.assertEqual(self.sup.task('PLAN-0001')['provider'], 'claude')
        self.assertEqual(self.sup.task('PLAN-0001')['build_worktree'], '/retained/partial-plan')

    def test_changed_dependencies_reject_whole_batch_at_import(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        dependent = assignment('M0001-02')
        dependent['depends_on'] = ['F001']
        self.sup.upd('F001', state='blocked')
        self.import_plan(plan(assignment(), dependent))
        self.assertIsNone(self.sup.task('M0001-01'))
        self.assertIsNone(self.sup.task('M0001-02'))
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'rejected')

    def test_import_rechecks_ownership_added_while_fetching_main(self):
        self.sup.upd('F001', state='done')
        self.sup.cfg.raw['planner']['allowed_roots'] = PLANNER['allowed_roots'] + ['packages/contracts/']
        self.sup.maybe_plan()
        value = plan(assignment(), dict(assignment('M0001-02'), owned_paths=['packages/contracts/src/career.ts']))
        policy = continuous.planner_policy(self.sup.cfg)
        continuous.validate_plan(value, self.sup.tasks(), self.sup.cfg.providers, self.sup.cfg.protected, 1, policy)
        sha = 'a' * 40
        self.sup.upd('PLAN-0001', state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)

        def fetch():
            self.assertFalse(self.sup.db.in_transaction)
            self.add_task('CAREER')
            self.sup.upd('CAREER', owned_paths=['packages/contracts/'])
            return 'b' * 40

        validate = continuous.validate_plan

        def locked_validate(*args, **kwargs):
            self.assertTrue(self.sup.db.in_transaction)
            return validate(*args)

        with patch.object(self.sup, 'fetch', side_effect=fetch), \
                patch.object(self.sup, 'git', return_value=json.dumps(value)), \
                patch.object(continuous, 'validate_plan', side_effect=locked_validate):
            self.sup.import_reviewed_plans()
        self.assertIsNone(self.sup.task('M0001-01'))
        self.assertIsNone(self.sup.task('M0001-02'))
        self.assertIsNone(self.sup.setting('import_outcome:PLAN-0001'))
        self.assertIn('CAREER', self.sup.task('PLAN-0001')['question'])
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'rejected')

    def test_goal_prompt_and_latest_import_outcome_survive_restart_and_later_plans(self):
        goals = ['Watch a match', 'Play a season']
        self.sup.cfg.raw['planner']['goals'] = goals
        self.config.write_text(json.dumps(self.sup.cfg.raw))
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        acceptance = '\n'.join(self.sup.task('PLAN-0001')['acceptance'])
        self.assertIn('goal, demo', acceptance)
        self.assertIn(json.dumps(goals), acceptance)
        self.assertIn('20..2000', acceptance)
        demo = 'Run the match viewer and watch a seeded match.'
        value = dict(plan(), goal=goals[0], demo=demo)
        self.import_plan(value)
        self.sup.db.close()
        self.sup = continuous.ContinuousSupervisor(self.config)
        self.sup.open_db()
        self.sup.upd('M0001-01', state='done')
        self.sup.maybe_plan()
        self.assertEqual(self.sup.planner_status()['task'], 'PLAN-0002')
        self.import_plan(dict(plan(assignment('M0002-01')), goal='Unknown goal', demo=demo), tid='PLAN-0002')
        status = self.sup.status_data()['planner']
        self.assertEqual((status['last_import'], status['goal'], status['demo']), ('PLAN-0001', goals[0], demo))
        self.sup.publish_planner_status()
        snapshot = continuous.core.Supervisor.status_data(self.sup)['planner']
        self.assertEqual((snapshot['goal'], snapshot['demo']), (goals[0], demo))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.sup.print_status()
        with patch.object(continuous.core, 'run_cmd', return_value=(0, '', '')):
            path, _ = self.sup.build_digest()
        for text in (output.getvalue(), path.read_text()):
            self.assertIn(goals[0], text)
            self.assertIn(demo, text)
        del self.sup.cfg.raw['planner']
        disabled = self.sup.planner_status()
        self.assertEqual(disabled['state'], 'disabled')
        self.assertEqual((disabled['last_import'], disabled['goal'], disabled['demo']), ('PLAN-0001', goals[0], demo))

    def test_import_rejects_legacy_plan_if_goals_are_now_configured(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan()
        self.sup.cfg.raw['planner']['goals'] = ['Watch a match']
        self.import_plan()
        self.assertIsNone(self.sup.task('M0001-01'))
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'rejected')
        self.assertIn('goal', self.sup.task('PLAN-0001')['question'])

    def test_status_tracks_plan_lifecycle_and_publishes_transitions_once(self):
        self.sup.upd('F001', state='done')
        self.assertEqual(self.sup.status_data()['planner']['state'], 'eligible')
        self.sup.set_setting('paused', '1')
        self.sup.maybe_plan()
        self.assertIsNone(self.sup.task('PLAN-0001'))
        self.assertIn('paused', self.sup.planner_status()['reason'])
        self.sup.set_setting('paused', '0')
        self.sup.maybe_plan()
        for state, expected in [('building', 'drafting'), ('review_pending', 'reviewing'),
                                ('reviewing', 'reviewing'), ('approved', 'integrating')]:
            self.sup.upd('PLAN-0001', state=state)
            self.assertEqual(self.sup.status_data()['planner']['state'], expected)
        self.sup.publish_planner_status()
        self.sup.publish_planner_status()
        self.assertEqual(self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'planner %'").fetchone()[0], 1)
        self.assertEqual(continuous.core.Supervisor.status_data(self.sup)['planner']['state'], 'integrating')

    def test_exhaustion_creates_one_reviewable_assignment(self):
        self.sup.upd('F001', state='done')
        self.sup.maybe_plan(); self.sup.maybe_plan()
        self.assertEqual(len(self.sup.tasks()), 2)
        task = self.sup.task('PLAN-0001')
        self.assertEqual(task['state'], 'queued')
        self.assertEqual(task['owned_paths'], ['docs/plans/plan-0001.json'])

    def test_bad_plan_returns_to_builder_before_core_commit(self):
        self.sup.upd('F001', state='done'); self.sup.maybe_plan()
        root = Path(self.tmp.name) / 'work'; root.mkdir()
        self.sup.upd('PLAN-0001', build_worktree=str(root))
        with patch.object(continuous.core.Supervisor, 'validate_and_commit') as commit:
            result = self.sup.validate_and_commit(self.sup.task('PLAN-0001'), root)
            self.assertFalse(result[0]); self.assertEqual(result[1], 'plan_validation'); commit.assert_not_called()

    def test_merged_exact_review_plan_imports_once(self):
        self.sup.upd('F001', state='done'); self.sup.maybe_plan()
        sha = 'a' * 40
        self.sup.upd('PLAN-0001', state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        with patch.object(self.sup, 'git', return_value=json.dumps(plan())):
            self.sup.import_reviewed_plans(); self.sup.import_reviewed_plans()
        self.assertEqual(self.sup.task('M0001-01')['state'], 'queued')
        self.assertEqual(self.sup.setting('imported:PLAN-0001'), 'yes')
        self.assertEqual(len(self.sup.tasks()), 3)

    def test_imported_plan_records_human_verification_note_for_operator_hardware_criteria(self):
        self.sup.upd('F001', state='done'); self.sup.maybe_plan()
        sha = 'a' * 40
        self.sup.upd('PLAN-0001', state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        task = assignment()
        task['acceptance'] = ["The live match view holds 60 fps on Riley's Mac during a full quarter.",
                              'Demonstrate a reproducible football behavior with controlled inputs.']
        with patch.object(self.sup, 'git', return_value=json.dumps(plan(task))):
            self.sup.import_reviewed_plans()
        notes = json.loads(self.sup.setting('human_verification_note:M0001-01'))
        self.assertEqual([n['criterion'] for n in notes], ['1'])
        self.assertTrue(any(e['message'].startswith('HUMAN VERIFICATION: M0001-01 needs human verification')
                            for e in self.sup.status_data()['events']))

    def test_missing_review_cannot_import(self):
        self.sup.upd('F001', state='done'); self.sup.maybe_plan()
        self.sup.upd('PLAN-0001', state='done')
        self.sup.import_reviewed_plans()
        self.assertIsNone(self.sup.task('M0001-01'))
        self.assertEqual(self.sup.task('PLAN-0001')['state'], 'done')
        self.assertIn('import rejected', self.sup.task('PLAN-0001')['question'])

    def test_unproductive_planning_is_bounded(self):
        self.sup.upd('F001', state='blocked')
        self.sup.maybe_plan(); self.sup.upd('PLAN-0001', state='blocked')
        self.sup.maybe_plan(); self.sup.upd('PLAN-0002', state='blocked')
        self.sup.maybe_plan()
        self.assertEqual(len(self.sup.tasks()), 3)
        self.assertTrue(self.sup.setting('planning_question'))

    def test_browser_bundle_is_retained_before_cleanup(self):
        root = Path(self.tmp.name) / 'candidate'
        (root / 'apps/web/dist').mkdir(parents=True)
        (root / 'apps/web/dist/index.html').write_text('<p>Checked bundle</p>')
        sha = 'b' * 40
        self.sup.upd('F001', state='done', build_worktree=str(root), approved_sha=sha, reviewed_sha=sha)
        release = self.sup.state_dir / 'releases' / sha
        def verify_export_before_cleanup(*args):
            self.assertTrue((release / 'web/index.html').is_file())
            self.assertEqual(json.loads((release / 'build.json').read_text())['reviewed_sha'], sha)
        with patch.object(continuous.core.Supervisor, 'guard_finish', side_effect=verify_export_before_cleanup) as finish:
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
            finish.assert_called_once()
        self.assertEqual((release / 'web/index.html').read_text(), '<p>Checked bundle</p>')
        self.assertEqual(json.loads((release / 'build.json').read_text())['reviewed_sha'], sha)
        self.assertFalse(any(e['message'].startswith('PLAYTEST:') for e in self.sup.status_data()['events']))

    def test_merge_exports_bundle_before_clearing_scratch(self):
        root = Path(self.tmp.name) / 'trees' / 'test-f001-b1'
        (root / 'apps/web/dist').mkdir(parents=True)
        (root / 'apps/web/dist/index.html').write_text('CHECKED')
        (root / '.runtime').mkdir()
        (root / '.runtime/check.log').write_text('scratch')
        self.sup.cfg.scratch_dirs = ['.runtime']
        sha = 'b' * 40
        self.sup.upd('F001', state='integrating', build_worktree=str(root), approved_sha=sha, reviewed_sha=sha,
                     owned_paths=['apps/web/'])
        release = self.sup.state_dir / 'releases' / sha
        clear_scratch = self.sup.clear_scratch
        def verify_export_then_clear(task_id, path):
            self.assertEqual((release / 'web/index.html').read_text(), 'CHECKED')
            clear_scratch(task_id, path)
        def guard(*args):
            self.assertFalse((root / '.runtime').exists())
            self.assertTrue((release / 'PLAYTEST.md').is_file())
            return 0, 'retained', ''
        view = {'state': 'MERGED', 'headRefOid': sha, 'baseRefName': 'main', 'mergeCommit': {'oid': sha}}
        with patch.object(self.sup, 'gh', return_value=(0, json.dumps(view), '')), \
                patch.object(self.sup, 'fetch'), patch.object(self.sup, 'is_ancestor', return_value=True), \
                patch.object(self.sup, 'git', return_value=''), \
                patch.object(self.sup, 'scratch_refusal', return_value=None), \
                patch.object(self.sup, 'clear_build_output', return_value={'removed': [], 'kept': None}), \
                patch.object(self.sup, 'clear_scratch', side_effect=verify_export_then_clear) as clear, \
                patch.object(self.sup, 'guard_call', side_effect=guard) as finish:
            self.sup.verify_and_done(self.sup.task('F001'), {'number': 7})
        clear.assert_called_once_with('F001', str(root))
        finish.assert_called_once()
        self.assertEqual(self.sup.task('F001')['state'], 'done')

    def test_missing_playtest_bundle_reports_why_export_was_skipped(self):
        root = Path(self.tmp.name) / 'candidate'
        source = root / BUNDLE['source']
        sha = 'b' * 40
        self.sup.upd('F001', state='done', build_worktree=str(root), approved_sha=sha, reviewed_sha=sha,
                     owned_paths=['apps/web/'])
        with patch.object(continuous.core.Supervisor, 'guard_finish') as finish:
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
        finish.assert_called_once()
        messages = [e['message'] for e in self.sup.status_data()['events']]
        self.assertIn('HEALTH: playtest export skipped for F001: bundle source missing: %s' % source, messages)
        self.assertFalse(any(m.startswith('PLAYTEST:') for m in messages))
        self.assertFalse((self.sup.state_dir / 'latest-build.json').exists())

    def test_human_checks_from_engine_tasks_reach_the_next_playtest_export_once(self):
        root = Path(self.tmp.name) / 'candidate'
        (root / 'apps/web/dist').mkdir(parents=True)
        (root / 'apps/web/dist/index.html').write_text('<p>Checked bundle</p>')
        self.sup.cfg.raw['mac_notifications'] = True
        self.add_task('F002')
        engine_sha, sha = 'e' * 40, 'b' * 40
        self.sup.upd('F002', state='done', acceptance=['Engine work.', "Holds 60 fps on Riley's Mac."])
        job = {'id': 7}
        self.sup.record_human_checks(self.sup.task('F002'), job, engine_sha, [
            {'criterion': '2', 'item': '', 'basis': 'hardware', 'reason': 'Frame timing needs the real Mac.'}])
        self.sup.db.commit()
        self.sup.upd('F001', state='done', build_worktree=str(root), approved_sha=sha, reviewed_sha=sha)
        with patch.object(continuous.core.Supervisor, 'guard_finish'), patch.object(continuous.subprocess, 'run') as notify:
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
            self.sup.flush_notices()
        release = self.sup.state_dir / 'releases' / sha
        build = json.loads((release / 'build.json').read_text())
        self.assertTrue(build['playtest'])
        self.assertEqual([(i['task'], i['sha'], i['criterion']) for i in build['human_verification']],
                         [('F002', engine_sha, '2')])
        doc = (release / 'PLAYTEST.md').read_text()
        self.assertIn('## Human verification', doc)
        self.assertIn('F002 criterion 2 (hardware): Frame timing needs the real Mac.', doc)
        self.assertIn("Holds 60 fps on Riley's Mac.", doc)
        message = next(e['message'] for e in self.sup.status_data()['events'] if e['message'].startswith('PLAYTEST:'))
        self.assertIn('Human verification (1): F002 criterion 2 (hardware)', message)
        self.assertIn('1 human check', notify.call_args.args[0][-1])
        self.assertEqual(self.sup.pending_human_checks(), [])
        other = 'c' * 40
        self.sup.upd('F001', approved_sha=other, reviewed_sha=other)
        with patch.object(continuous.core.Supervisor, 'guard_finish'):
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
        later = json.loads((self.sup.state_dir / 'releases' / other / 'build.json').read_text())
        self.assertEqual(later['human_verification'], [])
        self.assertFalse((self.sup.state_dir / 'releases' / other / 'PLAYTEST.md').exists())

    def test_playtest_notification_has_export_command_sha_changed_instructions_and_feedback(self):
        root = Path(self.tmp.name) / 'candidate with spaces'
        (root / 'apps/web/dist').mkdir(parents=True)
        (root / 'apps/web/dist/index.html').write_text('<p>Play me</p>')
        self.sup.state_dir = self.sup.state_dir / "exports with 'quotes'"
        self.sup.state_dir.mkdir()
        self.sup.cfg.raw['mac_notifications'] = True
        for index, owned, feedback in ((1, 'apps/web/', 'docs/FEEDBACK.md'),
                                       (2, 'docs/playtests/', 'docs/PLAYER NOTES.md')):
            with self.subTest(feedback=feedback):
                self.sup.cfg.raw['bundle']['feedback_file'] = feedback
                sha, base = str(index) * 40, 'a' * 40
                self.sup.upd('F001', state='done', owned_paths=[owned], base_sha=base,
                             build_worktree=str(root), approved_sha=sha, reviewed_sha=sha)
                instructions = 'docs/playtests/new.md\0docs/playtests/updated instructions.md\0'
                with patch.object(self.sup, 'git', return_value=instructions) as git, \
                        patch.object(continuous.core.Supervisor, 'guard_finish'), \
                        patch.object(continuous.subprocess, 'run') as notify:
                    self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
                    git.assert_called_once_with(str(root), 'diff', '--name-only', '--no-renames',
                                                '--diff-filter=AMT', '-z', base, sha, '--', 'docs/playtests/')
                    self.sup.flush_notices()
                notice = notify.call_args.args[0][-1]
                self.assertLessEqual(len(notice.encode()), continuous.NOTICE_BYTES)
                self.assertIn('PLAYTEST: build ' + sha[:12], notice)
                self.assertIn('docs/playtests/new.md, docs/playtests/updated instructions.md', notice)
                message = next(e['message'] for e in self.sup.status_data()['events']
                               if e['message'].startswith('PLAYTEST: build ' + sha))
                command = message.split('Run: ', 1)[1].split(' ; open ', 1)[0]
                self.assertEqual(shlex.split(command), ['python3', '-m', 'http.server', '8000', '--bind',
                                 '127.0.0.1', '--directory', str(self.sup.state_dir / 'releases' / sha / 'web')])
                self.assertIn('http://127.0.0.1:8000/', message)
                self.assertIn('docs/playtests/new.md, docs/playtests/updated instructions.md', message)
                self.assertIn('Record feedback with the build SHA in %s on main.' % feedback, message)
                metadata = json.loads((self.sup.state_dir / 'releases' / sha / 'build.json').read_text())
                self.assertEqual(metadata['playtest_instructions'], instructions.rstrip('\0').split('\0'))

    def test_playtest_instructions_list_only_walkthrough_markdown_and_count_evidence(self):
        root = Path(self.tmp.name) / 'candidate'
        (root / 'apps/web/dist').mkdir(parents=True)
        (root / 'apps/web/dist/index.html').write_text('<p>Play me</p>')
        self.sup.state_dir = self.sup.state_dir / ('long ' * 20).strip()
        self.sup.state_dir.mkdir()
        self.sup.cfg.raw['mac_notifications'] = True
        sha, base = 'c' * 40, 'a' * 40
        changed = ['docs/playtests/f003-evidence/%02d-roster.png' % i for i in range(40)]
        changed += ['docs/playtests/f003-evidence/%02d-state.json' % i for i in range(20)]
        changed += ['docs/playtests/f003/README.md', 'docs/playtests/f003/notes.md',
                    'docs/playtests/f003/setup.md', 'docs/playtests/f003/WALKTHROUGH.md']
        self.add_task('F003')
        self.sup.upd('F003', state='done', owned_paths=['docs/playtests/'], base_sha=base,
                     build_worktree=str(root), approved_sha=sha, reviewed_sha=sha)
        with patch.object(self.sup, 'git', return_value='\0'.join(changed) + '\0'), \
                patch.object(continuous.core.Supervisor, 'guard_finish'), \
                patch.object(continuous.subprocess, 'run') as notify:
            self.sup.guard_finish(self.sup.task('F003'), str(root), 'merged')
            self.sup.flush_notices()
        listed = ['docs/playtests/f003/WALKTHROUGH.md', 'docs/playtests/f003/README.md', 'docs/playtests/f003/notes.md']
        message = next(e['message'] for e in self.sup.status_data()['events'] if e['message'].startswith('PLAYTEST:'))
        self.assertIn('Instructions at this SHA: %s, +61 more changed files under docs/playtests/.' % ', '.join(listed),
                      message)
        self.assertNotIn('.png', message)
        self.assertNotIn('.json', message)
        command = message.split('Run: ', 1)[1].split(' ; open ', 1)[0]
        self.assertEqual(shlex.split(command), ['python3', '-m', 'http.server', '8000', '--bind', '127.0.0.1',
                                                '--directory', str(self.sup.state_dir / 'releases' / sha / 'web')])
        notice = notify.call_args.args[0][-1]
        self.assertLessEqual(len(notice.encode()), continuous.NOTICE_BYTES)
        self.assertTrue(notice.startswith('F003: PLAYTEST: build cccccccccccc. Instructions: docs/playtests/f003/WALKTHROUGH.md'))
        self.assertNotIn('.png', notice)
        metadata = json.loads((self.sup.state_dir / 'releases' / sha / 'build.json').read_text())
        self.assertEqual((metadata['playtest_instructions'], metadata['playtest_instructions_omitted']), (listed, 61))

    def test_playtest_notification_without_changed_instructions_uses_default_feedback(self):
        root = Path(self.tmp.name) / 'candidate'
        (root / 'apps/web/dist').mkdir(parents=True)
        (root / 'apps/web/dist/index.html').write_text('<p>Play me</p>')
        self.sup.cfg.raw['bundle'].pop('feedback_file', None)
        self.sup.upd('F001', state='done', owned_paths=['apps/web/'], base_sha='a' * 40,
                     build_worktree=str(root), approved_sha='b' * 40, reviewed_sha='b' * 40)
        with patch.object(self.sup, 'git', return_value=''), patch.object(continuous.core.Supervisor, 'guard_finish'):
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
        message = next(e['message'] for e in self.sup.status_data()['events'] if e['message'].startswith('PLAYTEST:'))
        self.assertIn('docs/FEEDBACK.md on main', message)
        self.assertNotIn('Instructions at this SHA:', message)

    def test_primary_with_operator_changes_is_not_updated(self):
        self.sup.upd('F001', state='done')
        with patch.object(continuous.core.Supervisor, 'verify_and_done'),\
                patch.object(self.sup, 'git', return_value='main\n') as git,\
                patch.object(self.sup, 'tree_status', return_value=' M human-notes.txt\n'):
            self.sup.verify_and_done(self.sup.task('F001'), {})
        self.assertEqual(git.call_count, 1)

    def test_question_notification_uses_arguments_and_is_not_repeated(self):
        self.sup.cfg.raw['mac_notifications'] = True
        message = 'BLOCKED: Need a decision about "college"; $(this stays text)'
        with patch.object(continuous.subprocess, 'run') as notify:
            self.sup.event('F001', message); self.sup.event('F001', message)
            self.sup.flush_notices(); self.sup.flush_notices()
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0][-1], 'F001: ' + message)
        self.assertNotIn('shell', notify.call_args.kwargs)

    def test_notification_does_not_commit_an_interrupted_task_transition(self):
        self.sup.cfg.raw['mac_notifications'] = True
        with self.assertRaises(SystemExit):
            with self.sup.tx():
                self.sup.upd('F001', state='blocked')
                self.sup.event('F001', 'BLOCKED: A decision is needed')
                raise SystemExit('interrupted transition')
        self.assertEqual(self.sup.task('F001')['state'], 'queued')
        pending = self.sup.db.execute("SELECT count(*) FROM settings WHERE key LIKE 'notice_pending:%'").fetchone()[0]
        self.assertEqual(pending, 0)

    def test_harness_bug_event_notifies_once_per_task(self):
        self.sup.cfg.raw['mac_notifications'] = True
        with patch.object(continuous.subprocess, 'run') as notify:
            for _ in range(2):
                self.sup.fail_build(self.sup.task('F001'), 'checks_failed', 'same failure')
            self.sup.flush_notices()
            self.sup.resume(task_id='F001')
            self.sup.fail_build(self.sup.task('F001'), 'checks_failed', 'same failure')
            self.sup.flush_notices()
        notify.assert_called_once()
        self.assertTrue(notify.call_args.args[0][-1].startswith('F001: HARNESS BUG:'))

    def test_mid_job_auth_failure_notifies_again_after_a_new_incident(self):
        self.sup.cfg.raw['mac_notifications'] = True
        message = 'provider codex auth failure; provider blocked (no attempt used)'
        with patch.object(continuous.subprocess, 'run') as notify:
            self.sup.event(None, message); self.sup.event(None, message)
            self.sup.flush_notices()
            self.sup.event(None, message)
            self.sup.flush_notices()
        self.assertEqual(notify.call_count, 2)

    def test_worker_bundle_is_removed_before_supervisor_checks(self):
        root = Path(self.tmp.name) / 'candidate'
        bundle = root / 'apps/web/dist'
        bundle.mkdir(parents=True)
        (bundle / 'index.html').write_text('WORKER-MADE')
        self.assertIsNone(self.sup.prepare_checks(str(root)))
        self.assertFalse(bundle.exists())
        self.sup.upd('F001', state='done', build_worktree=str(root), approved_sha='c' * 40, reviewed_sha='c' * 40)
        with patch.object(continuous.core.Supervisor, 'guard_finish'):
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
        self.assertFalse((self.sup.state_dir / 'releases' / ('c' * 40)).exists())

    def test_partial_export_does_not_keep_stale_files(self):
        root = Path(self.tmp.name) / 'candidate'
        bundle = root / 'apps/web/dist'
        bundle.mkdir(parents=True)
        (bundle / 'index.html').write_text('CURRENT')
        sha = 'd' * 40
        stale = self.sup.state_dir / 'releases' / (sha + '.pending') / 'web'
        stale.mkdir(parents=True)
        (stale / 'old.js').write_text('STALE')
        self.sup.upd('F001', state='done', build_worktree=str(root), approved_sha=sha, reviewed_sha=sha)
        with patch.object(continuous.core.Supervisor, 'guard_finish'):
            self.sup.guard_finish(self.sup.task('F001'), str(root), 'merged')
        exported = stale.parent.with_name(sha) / 'web'
        self.assertEqual((exported / 'index.html').read_text(), 'CURRENT')
        self.assertFalse((exported / 'old.js').exists())

    def test_planning_question_clears_when_real_work_progresses(self):
        self.sup.set_setting('planner_last_progress', '0')
        self.sup.set_setting('planning_question', 'Needs attention')
        self.sup.upd('F001', state='done')
        self.sup.clear_resolved_planning_question()
        self.assertIsNone(self.sup.setting('planning_question'))


class SharedPathTests(unittest.TestCase):
    def test_shared_docs_do_not_count_as_ownership_overlap(self):
        existing = [{'id': 'OTHER', 'state': 'queued', 'owned_paths': ['docs/playtests/', 'package.json'], 'depends_on': []}]
        task = assignment('M0001-01'); task['owned_paths'] = ['package.json', 'apps/web/x.ts']; task['depends_on'] = []
        with self.assertRaises(ValueError):
            continuous.validate_plan(plan(task), existing, {'codex': {}, 'claude': {}}, [], 1, continuous.PlannerPolicy(PLANNER))
        continuous.validate_plan(plan(task), existing, {'codex': {}, 'claude': {}}, [], 1, continuous.PlannerPolicy(PLANNER),
                                 shared=['package.json'])


class UnconfiguredProjectTests(unittest.TestCase):
    def test_project_without_planner_or_node_checks_only_runs_its_queue(self):
        with tempfile.TemporaryDirectory(prefix='autopilot-plain-') as tmp:
            root = Path(tmp)
            config = root / 'config.json'
            config.write_text(json.dumps({
                'project': 'plain', 'repo': str(root / 'repo'), 'github_repo': 'owner/plain', 'base_branch': 'main',
                'worktree_root': str(root / 'trees'), 'state_dir': str(root / 'state'), 'guard': '/bin/true',
                'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
                'checks': [['python3', '-m', 'unittest']], 'game_check': None,
                'billing': 'subscription-login-only', 'api_fallback': False, 'protected_paths': [],
            }))
            first = assignment('T001'); first['depends_on'] = []
            (root / 'tasks.json').write_text(json.dumps([first]))
            sup = continuous.ContinuousSupervisor(config); sup.init()
            try:
                self.assertEqual(sup.planner_status()['state'], 'disabled')
                sup.db.execute("UPDATE tasks SET state='done'"); sup.db.commit()
                sup.maybe_plan()
                self.assertEqual([t['id'] for t in sup.tasks()], ['T001'])
                self.assertNotIn('npm', sup.required_tools())
                (root / 'wt').mkdir(); (root / 'wt/package.json').write_text('{}')
                self.assertIsNone(sup.required_check_violation(str(root / 'wt'), 'HEAD'))
            finally:
                sup.db.close()


if __name__ == '__main__':
    unittest.main()
