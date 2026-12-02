import copy
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

HARNESS = Path(__file__).resolve().parents[1] / 'harness'
sys.path.insert(0, str(HARNESS))
import autopilot as core
import dashboard
import feedback
import ops

_MODULE_PATCHES = []


def setUpModule():
    home = tempfile.mkdtemp(prefix='ops-tests-autopilot-home-')
    _MODULE_PATCHES.extend([mock.patch.dict(os.environ, {'AUTOPILOT_HOME': home}),
                            mock.patch.object(core.capacity.os, 'getloadavg', return_value=(0, 0, 0))])
    for p in _MODULE_PATCHES:
        p.start()
    _MODULE_PATCHES.append(home)


def tearDownModule():
    home = _MODULE_PATCHES.pop()
    for p in reversed(_MODULE_PATCHES):
        p.stop()
    _MODULE_PATCHES.clear()
    shutil.rmtree(home, ignore_errors=True)


T = 1_800_000_000.0
CFG = dict(ops.DEFAULTS, enabled=True, configs=['/x/football.json', '/x/selfhost.json'], selfhost='/x/selfhost.json',
           notify=True)
HARNESS_BUG = 'HARNESS BUG: Consecutive integration failures with normalized detail gh pr merge failed: <number>.'


def project(name, selfhost=False, **extra):
    p = {'project': name, 'name': name, 'config': '/x/%s.json' % name, 'github_repo': 'owner/' + name,
         'selfhost': selfhost, 'supervisor': {'running': True, 'heartbeat_age': 20}, 'crashes': [], 'worktrees': 4,
         'paused': False, 'task_counts': {'done': 10, 'queued': 2}, 'events': [], 'last_event_id': 900,
         'failure_kinds': {}, 'blocked': [], 'diagnoses': [], 'task_ids': ['H001', 'H002'], 'health': {}}
    p.update(extra)
    return p


def quiet_snapshot():
    return {'at': T, 'since': T - 1800, 'operator': 'Riley', 'selfhost_providers': ['claude', 'codex'],
            'release': {'current': 'abc', 'sha': 'a' * 40, 'hold': None, 'recovery': None, 'canary': False, 'log': []},
            'disk_free_gb': 120.0, 'harness_prs': [], 'proposals': [],
            'projects': [project('football'), project('autopilot', selfhost=True)]}


def blocked(tid, question, since=T - 7200, kind='integration'):
    return {'id': tid, 'title': 'Task ' + tid, 'question': question, 'since': since, 'held': False, 'operator': False,
            'last_failure': {'kind': kind, 'detail': 'gh pr merge failed: 1'}}


def pr(number, title, merged_at, released=True, body=''):
    return {'number': number, 'title': title, 'body': body, 'merged_at': merged_at, 'merge_sha': 'b' * 40,
            'url': 'https://github.com/owner/repo/pull/%d' % number, 'head': 'fix', 'released': released}


class FakeLive:
    def __init__(self, fail_queue=False):
        self.calls = []
        self.fail_queue = fail_queue

    def resume(self, action):
        self.calls.append(('resume', action['project'], action['task']))

    def queue_diagnosis(self, task):
        if self.fail_queue:
            raise ops.OpsError('database is locked')
        self.calls.append(('diagnose', task['id']))
        return True

    def notify(self, text):
        self.calls.append(('notify', text))

    def publish_watch_log(self, section, t):
        self.calls.append(('watch', section))
        return 41, 'https://github.com/owner/autopilot/pull/41'


class DecideTests(unittest.TestCase):
    def test_quiet_snapshot_takes_no_action(self):
        state = {'last_pass_at': T - 1800, 'projects': {'football': {'running': True, 'health': {}},
                                                        'autopilot': {'running': True, 'health': {}}}}
        plan = ops.decide(quiet_snapshot(), state, CFG)
        self.assertEqual(plan, {'actions': [], 'findings': [], 'seen': [], 'deferred': {}})
        live = FakeLive()
        result = ops.apply(plan, quiet_snapshot(), state, live, CFG, T)
        self.assertEqual(live.calls, [])
        self.assertEqual(result['rows'], 0)
        self.assertEqual(state['last_pass_at'], T)

    def test_blocked_task_resumes_only_after_its_fix_is_merged_and_released(self):
        snap = quiet_snapshot()
        football = snap['projects'][0]
        football['blocked'] = [blocked('F018', 'Failed 3 attempts (last: checks_failed). Evidence preserved.', kind='checks_failed')]
        football['prs'] = [pr(93, 'Mentions F0181 only', T - 3600), pr(90, 'Fix flaky F018 timing test', T - 9000)]
        plan = ops.decide(snap, {}, CFG)
        self.assertFalse([a for a in plan['actions'] if a['type'] == 'resume'])

        sig = ops.block_signature('football', football['blocked'][0])
        snap['harness_prs'] = [pr(12, 'FIX-%s: handle merge retries' % sig, T - 3600, released=False)]
        plan = ops.decide(snap, {}, CFG)
        self.assertFalse([a for a in plan['actions'] if a['type'] == 'resume'])
        self.assertEqual(plan['seen'], ['release-wait:football:F018:12'])
        self.assertFalse(ops.decide(snap, {'seen': {plan['seen'][0]: T}}, CFG)['findings'])

        football['prs'].append(pr(94, 'F018: CPU budget instead of wall clock', T - 3600))
        plan = ops.decide(snap, {}, CFG)
        resumes = [a for a in plan['actions'] if a['type'] == 'resume']
        self.assertEqual([(a['task'], a['pr']) for a in resumes], [('F018', 94)])
        self.assertFalse([a for a in plan['actions'] if a['type'] == 'diagnose'])
        live = FakeLive()
        state = {}
        ops.apply(plan, snap, state, live, CFG, T)
        self.assertEqual(live.calls[0], ('resume', 'football', 'F018'))
        self.assertIn('Resumed: fix merged in #94', live.calls[-1][1])

    def test_operator_blocks_and_worker_questions_are_not_diagnosed(self):
        snap = quiet_snapshot()
        held = dict(blocked('M0013-03', 'Review requested revisions after 3 build attempts.'), held=True)
        fixtures = Path(__file__).with_name('fixtures') / 'messages'
        questions = []
        for name in ('f045-globs', 'h022-add-owned', 'split-f032-01'):
            fixture = json.loads((fixtures / (name + '.json')).read_text())
            questions.append(blocked(fixture['task'], fixture['stored_question'], since=T - 20000))
        snap['projects'][0]['blocked'] = [held, *questions]
        plan = ops.decide(snap, {}, CFG)
        self.assertEqual([a['type'] for a in plan['actions']], ['notify'] * len(questions))
        again = ops.decide(snap, {'notified': {a['key']: T for a in plan['actions']}}, CFG)
        self.assertEqual(again['actions'], [])

    def test_incidents_over_the_diagnosis_limit_are_queued_on_later_passes(self):
        snap = quiet_snapshot()
        snap['projects'][0]['events'] = [
            {'id': 901 + i, 'at': T - 60, 'task': None, 'message': 'tick error: Traceback\nKeyError: %r' % key}
            for i, key in enumerate(('alpha', 'beta', 'gamma'))]
        state = {'last_pass_at': T - 1800}
        plan = ops.decide(snap, state, CFG)
        first = [a['signature'] for a in plan['actions'] if a['type'] == 'diagnose']
        self.assertEqual((len(first), len(plan['deferred'])), (2, 1))
        live = FakeLive()
        ops.apply(plan, snap, state, live, CFG, T)

        later = quiet_snapshot()
        later['at'] = T + 1800
        plan = ops.decide(later, copy.deepcopy(state), CFG)
        second = [a['signature'] for a in plan['actions'] if a['type'] == 'diagnose']
        self.assertEqual(len(second), 1)
        self.assertEqual(set(first + second), {ops.signature('tick', 'football', "KeyError: '%s'" % k)
                                               for k in ('alpha', 'beta', 'gamma')})
        ops.apply(plan, later, state, live, CFG, T + 1800)
        self.assertEqual(state['deferred'], {})
        self.assertFalse(ops.decide(later, state, CFG)['actions'])

    def test_failed_diagnosis_enqueue_keeps_the_crash_for_the_next_pass(self):
        snap = quiet_snapshot()
        snap['projects'][1]['crashes'] = [{'file': 'python3-1.ips', 'coalition': 'com.autopilot.selfhost', 'proc': 'git',
                                           'parent': 'python3', 'exception': 'EXC_CRASH', 'signal': 'SIGABRT', 'at': 'x'}]
        state = {}
        plan = ops.decide(snap, state, CFG)
        result = ops.apply(plan, snap, state, FakeLive(fail_queue=True), CFG, T)
        self.assertTrue(result['errors'])
        self.assertEqual(len(state['deferred']), 1)
        later = quiet_snapshot()
        live = FakeLive()
        ops.apply(ops.decide(later, state, CFG), later, state, live, CFG, T + 1800)
        self.assertEqual([c[0] for c in live.calls], ['diagnose', 'watch'])
        self.assertEqual(state['deferred'], {})

    def test_worker_question_is_never_resumed_by_a_matching_merged_pr(self):
        snap = quiet_snapshot()
        snap['projects'][0]['blocked'] = [blocked('F030', 'Worker question: choose a direction?')]
        snap['projects'][0]['prs'] = [pr(94, 'F030: fix', T - 3600)]
        self.assertFalse(any(a['type'] == 'resume' for a in ops.decide(snap, {}, CFG)['actions']))

    def test_ops_and_diagnosis_prs_never_count_as_fixes(self):
        snap = quiet_snapshot()
        p = snap['projects'][0]
        p['blocked'] = [blocked('F018', 'Unknown failure')]
        p['prs'] = [dict(pr(1, 'F018 repair', T - 3600), head='ops/import-x'),
                    pr(2, 'DIAG-x: F018 diagnosis', T - 3600)]
        self.assertFalse(any(a['type'] == 'resume' for a in ops.decide(snap, {}, CFG)['actions']))

    def test_crashes_survive_unreadable_selfhost_and_deferred_overflow(self):
        snap = quiet_snapshot()
        snap['projects'][1].update(error='database unreadable', crashes=[
            {'file': 'python.ips', 'proc': 'git', 'parent': 'python', 'exception': 'EXC_CRASH', 'signal': 'SIGABRT'}])
        state = {'deferred': {str(i): {'kind': 'tick', 'project': 'football', 'title': 'tick',
                                      'evidence': [{'id': i}], 'at': T - 1800} for i in range(201)}}
        plan = ops.decide(snap, state, CFG)
        self.assertEqual(len(plan['deferred']), 202)
        ops.apply(plan, snap, state, FakeLive(), CFG, T)
        self.assertEqual(len(state['deferred']), 202)
        self.assertEqual(state['last_pass_at'], T)

    def test_health_requires_two_passes_and_excludes_limit_alerts(self):
        snap = quiet_snapshot()
        snap['projects'][0]['health'] = {'limit:attempts': 'Last attempt', 'idle': 'Spare capacity'}
        state = {}
        self.assertFalse(ops.decide(snap, state, CFG)['actions'])
        ops.apply(ops.decide(snap, state, CFG), snap, state, FakeLive(), CFG, T)
        plan = ops.decide(snap, state, CFG)
        self.assertEqual([a['type'] for a in plan['actions']], ['diagnose'])
        self.assertIn('idle', plan['actions'][0]['candidate']['evidence'][0]['code'])



class DiagnosisQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-ops-unit-')
        self.root = Path(self.tmp.name)
        home = mock.patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'autopilot-home')})
        home.start()
        self.addCleanup(home.stop)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'autopilot', 'display_name': 'Autopilot self-host', 'operator': 'Riley',
            'repo': str(self.root / 'repo'), 'github_repo': 'owner/autopilot', 'base_branch': 'main',
            'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'), 'guard': '/bin/true',
            'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False,
            'protected_paths': ['selfhost/', 'harness/release.py']}))
        (self.root / 'tasks.json').write_text(json.dumps([
            {'id': 'H001', 'title': 'Existing harness task', 'provider': 'codex', 'depends_on': [],
             'owned_paths': ['harness/autopilot.py'], 'acceptance': ['Works.']}]))
        sup = core.Supervisor(self.config)
        sup.init()
        sup.upd('H001', state='blocked', question=HARNESS_BUG)
        sup.close()
        self.cfg = dict(CFG, configs=[str(self.config)], selfhost=str(self.config))

    def tearDown(self):
        self.tmp.cleanup()

    def test_project_check_repairs_use_project_queue_and_dedupe_across_ops_passes(self):
        sup = core.Supervisor(self.config).open_db()
        sup.upd('H001', state='queued')
        context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': ['python3', '-m', 'unittest'],
                   'checks': ['/checks/failed', '/checks/base'], 'environment': {},
                   'evidence': [{'tail': 'FAIL: test_clock (clock.Timer)', 'rc': 1}]}
        sup.record_check_attribution({'id': 1, 'kind': 'carry', 'task_id': 'H001'}, context, 'base_broken')
        sup.close()
        snap = self.snapshot()
        plan = ops.decide(snap, {}, self.cfg)
        actions = [a for a in plan['actions'] if a['type'] == 'check_repairs']
        self.assertEqual(len(actions), 1)
        live = ops.Live(self.cfg, self.root)
        live.queue_project_check_repairs(actions[0]['config'])
        live.queue_project_check_repairs(actions[0]['config'])
        sup = core.Supervisor(self.config).open_db()
        try:
            repairs = [t for t in sup.tasks() if t['id'].startswith('CHECK-MAIN-')]
            self.assertEqual(len(repairs), 1)
            sup.cfg.checks = [context['command']]
            self.assertFalse(sup.check_dispatch_paused(repairs[0]))
            self.assertTrue(sup.check_dispatch_paused(sup.task('H001')))
            with mock.patch.object(sup, 'start_check') as start:
                sup.run_checks(repairs[0], 'validate', 'job:1', str(sup.cfg.repo), job_id=1)
            self.assertEqual(start.call_args.args[4], [context['command']])
        finally:
            sup.close()
        self.assertEqual(self.snapshot()['projects'][0]['check_repair_requests'], [])

    def test_persistent_check_repair_routing_error_is_logged_only_once(self):
        snap = quiet_snapshot()
        snap['projects'][0]['check_repair_requests'] = [1]
        plan = ops.decide(snap, {}, CFG)
        live = FakeLive()
        live.queue_project_check_repairs = mock.Mock(side_effect=ops.OpsError('protected diagnostic path'))
        state = {}
        self.assertEqual(ops.apply(plan, snap, state, live, CFG, T)['rows'], 1)
        self.assertEqual(ops.apply(plan, snap, state, live, CFG, T + 1)['rows'], 0)
        self.assertEqual(len([c for c in live.calls if c[0] == 'watch']), 1)

    def test_one_unsafe_check_repair_does_not_block_other_requests(self):
        sup = core.Supervisor(self.config).open_db()
        context = {'base': 'a' * 40, 'head': 'b' * 40, 'command': ['node', '--test'],
                   'checks': ['/checks/failed'], 'environment': {}, 'evidence': [{'tail': 'FAIL: test_one'}]}
        try:
            sup.record_check_attribution({'id': 1, 'kind': 'carry', 'task_id': 'H001'}, context, 'base_broken')
            sig = sup.check_ledger('broken_check:')[0]['signature']
            sup.cfg.protected.append('docs/diagnoses/CHECK-MAIN-%s.md' % sig)
            other = dict(context, command=['python3', '-m', 'unittest'])
            sup.record_check_attribution({'id': 2, 'kind': 'carry', 'task_id': 'H001'}, other, 'base_broken')
            with self.assertRaises(ops.OpsError):
                ops.queue_check_repairs(sup)
            rows = list(sup.db.execute('SELECT state FROM directions ORDER BY id'))
            self.assertEqual([r[0] for r in rows], ['received', 'recorded'])
            self.assertEqual(len([t for t in sup.tasks() if t['id'].startswith('CHECK-MAIN-')]), 1)
        finally:
            sup.close()

    def snapshot(self):
        db = dashboard.open_readonly(self.root / 'state')
        try:
            data = ops.read_db(db, None, T - 1800)
        finally:
            db.close()
        snap = quiet_snapshot()
        snap['projects'] = [project('autopilot', selfhost=True, config=str(self.config), **data)]
        return snap

    def test_unknown_block_becomes_one_diagnosis_task_across_passes(self):
        live = ops.Live(self.cfg, self.root, notifier=lambda text: None)
        published = []
        live.publish_watch_log = lambda section, t: published.append(section) or (7, None)
        state = {}
        snap = self.snapshot()
        self.assertEqual(snap['projects'][0]['blocked'][0]['id'], 'H001')
        plan = ops.decide(snap, state, self.cfg)
        diagnoses = [a for a in plan['actions'] if a['type'] == 'diagnose']
        self.assertEqual(len(diagnoses), 1)
        task = diagnoses[0]['task']
        self.assertTrue(task['title'].startswith('Diagnose: '))
        self.assertTrue(all(p.startswith('docs/diagnoses/') for p in task['owned_paths']))
        ops.apply(plan, snap, state, live, self.cfg, T)
        self.assertEqual(len(published), 1)
        self.assertIn(task['id'], published[0])

        sup = core.Supervisor(self.config)
        sup.open_db()
        try:
            row = sup.task(task['id'])
            self.assertEqual((row['state'], row['owned_paths']), ('queued', task['owned_paths']))
        finally:
            sup.close()

        later = self.snapshot()
        later['at'] = T + 1800
        for prior in (state, {}):
            plan = ops.decide(later, copy.deepcopy(prior), self.cfg)
            self.assertFalse([a for a in plan['actions'] if a['type'] == 'diagnose'])
        self.assertFalse(live.queue_diagnosis(task))
        db = dashboard.open_readonly(self.root / 'state')
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks WHERE id LIKE 'DIAG-%'").fetchone()[0], 1)
        finally:
            db.close()

    def test_repeated_same_cause_interventions_become_one_diagnosis(self):
        def operator(*args):
            with mock.patch('sys.stdout'):
                self.assertEqual(core.main(['--config', str(self.config), *args]), 0)
        operator('note', 'H001', 'Removed the private_data mount by hand for F039', '--cause', 'environment')
        operator('note', 'H001', 'Removed the private_data mount by hand for F010', '--cause', 'environment')
        operator('note', 'H001', 'Removed the private_data mount by hand for F011', '--cause', 'other')
        live = ops.Live(self.cfg, self.root, notifier=lambda text: None)
        live.publish_watch_log = lambda section, t: (7, None)
        now = core.now()

        def snapshot():
            db = dashboard.open_readonly(self.root / 'state')
            try:
                data = ops.read_db(db, None, now - 1800, now)
            finally:
                db.close()
            snap = dict(quiet_snapshot(), at=now, since=now - 1800)
            snap['projects'] = [project('autopilot', selfhost=True, config=str(self.config), **data)]
            return snap

        def intervention_diagnoses(plan):
            return [a for a in plan['actions'] if a['type'] == 'diagnose' and a['candidate']['kind'] == 'intervention']

        state = {}
        snap = snapshot()
        self.assertEqual(len(snap['projects'][0]['interventions']), 3)
        plan = ops.decide(snap, state, self.cfg)
        found = intervention_diagnoses(plan)
        self.assertEqual(len(found), 1)
        sig = ops.intervention_signature('environment', core.normalize_failure_detail(
            'Removed the private_data mount by hand for F039'))
        self.assertEqual(found[0]['task']['id'], 'DIAG-' + sig)
        self.assertEqual(found[0]['candidate']['evidence'][0]['count'], 2)
        ops.apply(plan, snap, state, live, self.cfg, now)
        for prior in (state, {}):
            self.assertFalse(intervention_diagnoses(ops.decide(snapshot(), copy.deepcopy(prior), self.cfg)))

        linked = snapshot()
        linked['projects'][0]['task_ids'] = ['H001']
        self.assertIn(sig, linked['projects'][0]['linked_signatures'])
        self.assertFalse(intervention_diagnoses(ops.decide(linked, {}, self.cfg)))
        linked['projects'][0]['linked_signatures'] = []
        self.assertEqual(len(intervention_diagnoses(ops.decide(linked, {}, self.cfg))), 1)
        stale = dict(linked, at=now + 86400)
        self.assertFalse(intervention_diagnoses(ops.decide(stale, {}, self.cfg)))

    def test_proposal_validation_guards_the_tasks_file(self):
        tasks = json.loads((self.root / 'tasks.json').read_text())
        sig = 'abcdef0123'
        proposal = {'id': 'FIX-' + sig, 'title': 'Retry merges without blocking', 'provider': 'claude',
                    'depends_on': ['H001'], 'owned_paths': ['harness/autopilot.py'], 'acceptance': ['Focused test.']}
        data = {'signature': sig, 'diagnosis': 'Merge retries reuse a stale PR head.', 'proposed_task': proposal}
        self.assertEqual(ops.validate_proposal(str(self.config), sig, data, tasks), proposal)
        with self.assertRaises(PermissionError):
            ops.validate_proposal(str(self.config), sig, dict(data, proposed_task=dict(
                proposal, owned_paths=['selfhost/tasks.json'])), tasks)
        for bad in (dict(proposal, id='H099'), dict(proposal, depends_on=['H404']), dict(proposal, provider='gpt'),
                    dict(proposal, provider=[]), dict(proposal, owned_paths=['./selfhost/tasks.json']),
                    dict(proposal, depends_on=[proposal['id']]), dict(proposal, extra='unexpected')):
            with self.assertRaises(ValueError):
                ops.validate_proposal(str(self.config), sig, dict(data, proposed_task=bad), tasks)
        with self.assertRaises(ValueError):
            ops.validate_proposal(str(self.config), sig, data, tasks + [dict(proposal, title='Conflicting definition')])
        with self.assertRaises(ValueError):
            ops.validate_proposal(str(self.config), sig, data, [dict(tasks[0], depends_on=[proposal['id']])])
        self.assertIsNone(ops.validate_proposal(str(self.config), sig, dict(data, proposed_task=None), tasks))


    def test_resume_rechecks_the_snapshot_and_operator_state(self):
        live = ops.Live(self.cfg, self.root)
        sup = live.supervisor(self.config)
        task = sup.task('H001')
        action = {'config': str(self.config), 'task': 'H001', 'since': task['updated_at'], 'pr': 1, 'url': None}
        sup.upd('H001', question='Changed since snapshot')
        sup.close()
        with self.assertRaises(ops.OpsError):
            live.resume(action)
        sup = live.supervisor(self.config)
        sup.event('H001', 'operator block: needs a decision')
        action['since'] = sup.task('H001')['updated_at']
        sup.close()
        with self.assertRaises(ops.OpsError):
            live.resume(action)
        sup = live.supervisor(self.config)
        self.assertEqual(sup.task('H001')['state'], 'blocked')
        sup.close()

    def test_crash_report_body_and_labels_are_collected_without_db_writes(self):
        crashes = self.root / 'crashes'
        crashes.mkdir()
        body = {'coalitionName': 'com.autopilot.test', 'procName': 'git', 'parentProc': 'python',
                'exception': {'type': 'EXC_CRASH', 'signal': 'SIGABRT'}}
        path = crashes / 'git.ips'
        path.write_text('{}\n' + json.dumps(body))
        os.utime(path, (T, T))
        raw = json.loads(self.config.read_text())
        raw.update(service_label='com.autopilot.test', heartbeat_label='com.autopilot.heartbeat')
        self.config.write_text(json.dumps(raw))
        live = ops.Live(self.cfg, self.root)
        live.worktrees = lambda cfg: 3
        before = {p: p.read_bytes() for p in (self.root / 'state').glob('autopilot.sqlite3*')}
        reports = ops.crash_reports([str(crashes)], T - 1)
        p = ops.read_project(live, self.config, {}, T - 1800, reports, T)
        self.assertEqual((p['worktrees'], p['paused'], p['task_counts']), (3, False, {'blocked': 1}))
        self.assertEqual(p['crashes'][0]['coalition'], 'com.autopilot.test')
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_disabled_and_locked_passes_do_not_collect_or_act(self):
        path = self.root / 'ops.json'
        path.write_text(json.dumps(dict(self.cfg, enabled=False)))
        with mock.patch.object(ops, 'collect', side_effect=AssertionError('must not collect')):
            self.assertEqual(ops.run_once(path, self.root), 'disabled')
            path.write_text(json.dumps(dict(self.cfg, enabled=True)))
            with (self.root / 'ops.lock').open('w') as lock:
                ops.fcntl.flock(lock, ops.fcntl.LOCK_EX | ops.fcntl.LOCK_NB)
                self.assertEqual(ops.run_once(path, self.root), 'another ops pass is active')

    def test_enabled_pass_writes_snapshot_state_and_log_including_errors(self):
        path = self.root / 'ops.json'
        path.write_text(json.dumps(self.cfg))
        snap = quiet_snapshot()
        for fails in (False, True):
            with self.subTest(fails=fails):
                live = FakeLive(fail_queue=fails)
                if fails:
                    snap['projects'][0]['events'] = [
                        {'id': 901, 'at': T, 'task': None, 'message': 'tick error: KeyError: alpha'}]
                with mock.patch.object(ops, 'collect', return_value=snap), \
                        mock.patch.object(feedback, 'locked_pass', return_value={'results': [], 'rows': []}):
                    result = ops.run_once(path, self.root, live=live, t=T)
                self.assertEqual(json.loads((self.root / 'ops-snapshot.json').read_text()), snap)
                self.assertEqual(json.loads(ops.state_path(self.root).read_text())['last_pass_at'], T)
                entry = json.loads(ops.log_path(self.root).read_text().splitlines()[-1])
                self.assertEqual(entry['actions'], len(entry['planned_actions']))
                if fails:
                    self.assertIn('diagnose: database is locked', entry['errors'])
                    self.assertIn('errors: diagnose: database is locked', result)
                    self.assertEqual(entry['planned_actions'][0]['type'], 'diagnose')
                else:
                    self.assertEqual((result, live.calls, entry['errors']), ('quiet', [], []))
                with mock.patch('builtins.print') as printed:
                    ops.print_status(path, self.root)
                self.assertIn(entry, [json.loads(call.args[0]) for call in printed.call_args_list[1:]])


    def test_feedback_rows_join_the_watch_log_and_a_failed_feedback_pass_does_not_stop_ops(self):
        path = self.root / 'ops.json'
        path.write_text(json.dumps(self.cfg))
        row = ('test', 'FB1 harrison: Season freezes', 'Feedback attached to F001: evidence for unfinished task F001')
        live = FakeLive()
        with mock.patch.object(ops, 'collect', return_value=quiet_snapshot()), \
                mock.patch.object(feedback, 'locked_pass', return_value={'results': [], 'rows': [row]}) as intake:
            self.assertEqual(ops.run_once(path, self.root, live=live, t=T), '1 finding(s), 0 action(s)')
        self.assertEqual(intake.call_args.args[1:], (self.root, T))
        self.assertIn('| test | FB1 harrison: Season freezes |', live.calls[-1][1])
        live = FakeLive()
        with mock.patch.object(ops, 'collect', return_value=quiet_snapshot()), \
                mock.patch.object(feedback, 'locked_pass', side_effect=ops.sqlite3.OperationalError('database is locked')):
            ops.run_once(path, self.root, live=live, t=T + 60)
        self.assertIn('Feedback pass failed: database is locked', live.calls[-1][1])
        entry = json.loads(ops.log_path(self.root).read_text().splitlines()[-1])
        self.assertEqual(entry['feedback'], {'error': 'database is locked'})


FAKE_CLI = r"""
import json
from pathlib import Path
import subprocess
import sys

root = Path(ROOT)
git = REAL_GIT
kind = Path(sys.argv[0]).name
args = sys.argv[1:]
with (root / 'calls.jsonl').open('a') as f:
    f.write(json.dumps([kind, args]) + '\n')

def run(*args):
    return subprocess.check_output([git, *args], text=True).strip()

def option(name):
    return args[args.index(name) + 1]

if kind == 'provider':
    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty'})
          if 'auth' in args else 'ChatGPT login')
    raise SystemExit(0)
if kind == 'ps':
    print('S Mon Nov 30 12:00:00 2026' if '-p' in args else '1 1 S Mon Nov 30 12:00:00 2026')
    raise SystemExit(0)
if kind == 'git':
    rc = subprocess.call([git, *args])
    if rc == 0 and args[0] == 'push':
        state_path = root / 'github.json'
        state = json.loads(state_path.read_text())
        for pr in state.get('prs', []):
            if pr['state'] == 'OPEN':
                pr['headRefOid'] = run('--git-dir=' + str(root / 'remote.git'), 'rev-parse',
                                       'refs/heads/' + pr['head'])
        state_path.write_text(json.dumps(state))
    raise SystemExit(rc)
if kind == 'guard':
    if args[0] == 'create':
        subprocess.check_call([git, '-C', option('--repo'), 'worktree', 'add', '-b', option('--branch'),
                               option('--path'), option('--base')], stdout=subprocess.DEVNULL)
    elif args[0] == 'finish':
        subprocess.check_call([git, '-C', str(root / 'repo'), 'worktree', 'remove', option('--path')])
    print('finished')
    raise SystemExit(0)
state_path = root / 'github.json'
state = json.loads(state_path.read_text())
prs = state.setdefault('prs', [])
if args[0] == 'repo':
    print(json.dumps({'isPrivate': not state.get('public')}))
    raise SystemExit(0)
cmd = args[1]
if cmd == 'list':
    result = [p for p in prs if p['head'] == option('--head')]
elif cmd == 'create':
    head = option('--head')
    if any(p['head'] == head and p['state'] == 'OPEN' for p in prs):
        raise SystemExit(1)
    sha = run('--git-dir=' + str(root / 'remote.git'), 'rev-parse', 'refs/heads/' + head)
    prs.append({'number': len(prs) + 1, 'url': 'https://example.invalid/pull/' + str(len(prs) + 1),
                'headRefOid': sha, 'head': head, 'state': 'OPEN'})
    result = None
else:
    target = args[2]
    pr = next(p for p in reversed(prs) if str(p['number']) == target or p['head'] == target)
    if cmd == 'merge':
        if state.get('merge_fail'):
            raise SystemExit(1)
        assert option('--match-head-commit') == pr['headRefOid']
        subprocess.check_call([git, '--git-dir=' + str(root / 'remote.git'), 'update-ref',
                               'refs/heads/main', pr['headRefOid']])
        pr['state'] = 'MERGED'
    elif cmd == 'close':
        if state.get('close_fail'):
            raise SystemExit(1)
        pr['state'] = 'CLOSED'
    elif cmd == 'reopen':
        pr['state'] = 'OPEN'
    if cmd in ('merge', 'close') and '--delete-branch' in args:
        subprocess.check_call([git, '--git-dir=' + str(root / 'remote.git'), 'update-ref',
                               '-d', 'refs/heads/' + pr['head']])
    result = pr
state_path.write_text(json.dumps(state))
if result is not None:
    print(json.dumps(result))
"""


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-ops-publish-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.real_git = shutil.which('git')
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Ops Test')
        self.git('config', 'user.email', 'ops@example.invalid')
        self.sig = 'abcdef0123'
        self.tid = 'DIAG-' + self.sig
        self.task = {'id': 'FIX-' + self.sig, 'title': 'Retry merges without blocking', 'provider': 'claude',
                     'depends_on': ['H001'], 'owned_paths': ['harness/autopilot.py'], 'acceptance': ['Focused test.']}
        self.data = {'signature': self.sig, 'diagnosis': 'Stale PR head.', 'proposed_task': self.task}
        (self.repo / 'selfhost').mkdir()
        (self.repo / 'docs/diagnoses').mkdir(parents=True)
        self.tasks = [{'id': 'H001', 'title': 'Existing harness task', 'provider': 'codex', 'depends_on': [],
                       'owned_paths': ['harness/autopilot.py'], 'acceptance': ['Works.']}]
        (self.repo / ops.TASKS_FILE).write_text(json.dumps(self.tasks, indent=2) + '\n')
        self.artifact = 'docs/diagnoses/' + self.tid + '.json'
        (self.repo / self.artifact).write_text(json.dumps(self.data))
        (self.repo / ops.WATCH_LOG).write_text('Existing log.\n\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.sha = self.git('rev-parse', 'HEAD')
        subprocess.run([self.real_git, 'clone', '--bare', str(self.repo), str(self.root / 'remote.git')],
                       check=True, capture_output=True)
        self.git('remote', 'add', 'origin', str(self.root / 'remote.git'))
        self.git('fetch', 'origin')
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        for name in ('git', 'gh', 'guard', 'ps', 'provider'):
            path = self.bin / name
            path.write_text('#!' + sys.executable + '\nROOT = ' + repr(str(self.root)) + '\nREAL_GIT = '
                            + repr(self.real_git) + '\n' + FAKE_CLI)
            path.chmod(0o755)
        environment = mock.patch.dict(os.environ, {'PATH': str(self.bin) + os.pathsep + os.environ['PATH']})
        environment.start()
        self.addCleanup(environment.stop)
        (self.root / 'github.json').write_text('{}')
        self.config = self.root / 'config.json'
        self.raw = {'project': 'ops-test', 'repo': str(self.repo), 'github_repo': 'owner/autopilot',
                    'base_branch': 'main', 'tasks_file': str(self.repo / ops.TASKS_FILE),
                    'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'),
                    'git': str(self.bin / 'git'), 'gh': str(self.bin / 'gh'), 'guard': str(self.bin / 'guard'),
                    'providers': {'codex': {'executable': str(self.bin / 'provider')},
                                  'claude': {'executable': str(self.bin / 'provider')}},
                    'checks': [[sys.executable, '-c', 'raise SystemExit(0)']], 'game_check': None,
                    'billing': 'subscription-login-only', 'api_fallback': False, 'protected_paths': ['selfhost/']}
        self.config.write_text(json.dumps(self.raw))
        sup = core.Supervisor(self.config)
        sup.init()
        sup.close()
        self.cfg = dict(CFG, configs=[str(self.config)], selfhost=str(self.config))
        self.live = ops.Live(self.cfg, self.root, notifier=lambda text: None)
        self.live.queue_diagnosis(ops.diagnosis_task(self.sig, 'unknown failure', 'ops-test', {}, ['codex', 'claude']))
        sup = self.live.supervisor(self.config)
        sup.upd(self.tid, state='done', provider='codex', candidate_sha=self.sha, reviewed_sha=self.sha,
                approved_sha=self.sha)
        sup.close()
        self.action = {'diagnosis_task': self.tid, 'proposal': self.task}
        self.review_mode = 'none'
        self.review_calls = []
        patch = mock.patch.object(core.Supervisor, 'launch_review', self.fake_review)
        patch.start()
        self.addCleanup(patch.stop)

    def git(self, *args):
        return subprocess.check_output([self.real_git, '-C', str(self.repo), *args], text=True,
                                       stderr=subprocess.PIPE).strip()

    def fake_review(self, task, provider):
        self.review_calls.append((task['candidate_sha'], provider))
        if self.review_mode == 'none':
            return
        sup = self.live.gate_supervisor()
        try:
            wt, failure = sup.integration_tree(task, task['candidate_sha'])
            self.assertIsNone(failure)
            sup.upd(task['id'], state='reviewing')
            jid = sup.db.execute("INSERT INTO jobs(task_id,kind,provider,state,candidate_sha,worktree) "
                                 "VALUES (?,'review',?,'completing',?,?)",
                                 (task['id'], provider, task['candidate_sha'], wt)).lastrowid
            sup.db.commit()
            jd = sup.state_dir / 'jobs' / str(jid)
            jd.mkdir()
            core.write_json(jd / 'baseline.json', {'head': task['candidate_sha'], 'status': sup.tree_status(wt)})
            core.write_json(jd / 'review_context.json', sup.review_context(sup.task(task['id'])))
            finding = {'severity': 'major', 'file': 'selfhost/tasks.json:1', 'detail': 'Incorrect import.',
                       'criterion': '1', 'regression': {'steps': '', 'before': '', 'after': ''}}
            res = {'verdict': 'revise' if self.review_mode == 'rejected' else 'approve',
                   'reviewed_sha': 'f' * 40 if self.review_mode == 'stale' else task['candidate_sha'],
                   'summary': 'Reviewed.', 'findings': [finding] if self.review_mode == 'rejected' else [],
                   'prior_findings': [], 'dispute_rulings': [], 'checks': [], 'lessons': []}
            sup.finish_review(sup.job_row(jid), sup.task(task['id']), {'kind': 'ok', 'result': res}, jd)
        finally:
            sup.close()

    def calls(self, kind=None, command=None):
        path = self.root / 'calls.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [args for name, args in rows if (not kind or kind == name) and (not command or command in args)]

    def assert_unmerged(self):
        self.assertEqual(self.calls('gh', 'merge'), [])
        sup = self.live.supervisor(self.config)
        try:
            self.assertIsNone(sup.task(self.task['id']))
        finally:
            sup.close()
        state = json.loads((self.root / 'github.json').read_text())
        self.assertTrue(all(pr['state'] == 'CLOSED' for pr in state.get('prs', [])))

    def configure_check(self, script, timeout=10):
        self.raw.update(checks=[[sys.executable, '-c', script]], check_timeout_seconds=timeout, kill_grace_seconds=0.1)
        self.config.write_text(json.dumps(self.raw))
        self.live = ops.Live(self.cfg, self.root, notifier=lambda text: None)

    def test_failing_configured_check_never_merges_or_queues_import(self):
        self.configure_check('raise SystemExit(1)')
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()
        self.assertEqual(self.review_calls, [])
        self.assertEqual(self.git('show', 'origin/main:' + ops.TASKS_FILE), json.dumps(self.tasks, indent=2))

    def test_timed_out_check_never_merges_or_queues_import(self):
        self.configure_check('import time; time.sleep(2)', timeout=0.05)
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()

    def test_none_rejected_and_stale_approvals_never_merge_or_queue(self):
        for mode in ('none', 'rejected', 'stale'):
            with self.subTest(mode=mode):
                self.review_mode = mode
                for _ in range(2):
                    with self.assertRaises(ops.OpsError):
                        self.live.import_proposal(self.action)
                self.assert_unmerged()
        self.assertTrue(all(provider == 'claude' for sha, provider in self.review_calls))

    def test_exact_supervisor_approval_merges_and_imports_once_after_state_loss(self):
        self.review_mode = 'approved'
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()
        self.assertTrue(self.live.import_proposal(self.action))
        merges = self.calls('gh', 'merge')
        self.assertEqual(len(merges), 1)
        generated = merges[0][merges[0].index('--match-head-commit') + 1]
        self.assertEqual(generated, self.review_calls[0][0])
        view = json.loads((self.root / 'github.json').read_text())['prs'][0]
        self.assertEqual(view['head'], 'ops/import-' + self.sig)
        pushes = len(self.calls('git', 'push'))
        checks = len(list((self.root / 'ops-gates/checks').glob('*/result.json')))
        self.assertEqual(json.loads(self.git('show', 'origin/main:' + ops.TASKS_FILE)), self.tasks + [self.task])
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.sha)
        self.assertFalse(self.live.import_proposal(self.action))
        sup = self.live.supervisor(self.config)
        try:
            row = sup.task(self.task['id'])
            self.assertEqual({k: row[k] for k in ops.TASK_FIELDS}, self.task)
            events = [r[0] for r in sup.db.execute('SELECT message FROM events WHERE task_id=?', (self.task['id'],))]
            self.assertEqual(len(events), 1)
            for text in (self.tid, self.sha, generated, 'claude', 'independent approval'):
                self.assertIn(text, events[0])
            sup.db.execute('DELETE FROM tasks WHERE id=?', (self.task['id'],))
            sup.db.commit()
        finally:
            sup.close()
        self.live = ops.Live(self.cfg, self.root, notifier=lambda text: None)
        self.assertTrue(self.live.import_proposal(self.action))
        self.assertEqual(len(self.calls('gh', 'merge')), 1)
        self.assertEqual(len(self.calls('git', 'push')), pushes)
        self.assertEqual(len(list((self.root / 'ops-gates/checks').glob('*/result.json'))), checks)
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + view['head']), '')

    def test_unapproved_or_changed_diagnosis_is_rejected_before_publication(self):
        sup = self.live.supervisor(self.config)
        sup.upd(self.tid, reviewed_sha='f' * 40)
        sup.close()
        with self.assertRaises(ValueError):
            self.live.import_proposal(self.action)
        sup = self.live.supervisor(self.config)
        sup.upd(self.tid, reviewed_sha=self.sha)
        sup.close()
        (self.repo / self.artifact).write_text(json.dumps(dict(self.data, diagnosis='Changed after review.')))
        self.git('add', self.artifact)
        self.git('commit', '-qm', 'changed diagnosis')
        self.git('push', 'origin', 'main')
        with self.assertRaises(ValueError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()
        self.assertEqual(self.calls('git', 'commit-tree'), [])
        current = self.git('rev-parse', 'HEAD')
        sup = self.live.supervisor(self.config)
        sup.upd(self.tid, candidate_sha=current, reviewed_sha=current, approved_sha=current)
        sup.close()
        self.configure_check('raise SystemExit(1)')
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()

    def test_watch_log_failing_check_keeps_rows_and_main_prefix(self):
        self.configure_check('raise SystemExit(1)')
        snap = quiet_snapshot()
        plan = {'actions': [], 'findings': [('ops-test', 'Tick error', 'Diagnosed')], 'seen': [], 'deferred': {}}
        state = {}
        result = ops.apply(plan, snap, state, self.live, self.cfg, T)
        self.assertTrue(result['errors'])
        self.assertEqual(state['pending_log'], [['ops-test', 'Tick error', 'Diagnosed']])
        self.assert_unmerged()
        self.assertEqual((self.repo / ops.WATCH_LOG).read_text(), 'Existing log.\n\n')
        view = json.loads((self.root / 'github.json').read_text())['prs'][0]
        text = self.git('show', view['headRefOid'] + ':' + ops.WATCH_LOG)
        self.assertTrue(text.startswith('Existing log.\n\n'))
        self.assertIn('ops pass', text)


    def test_same_provider_approval_is_rejected(self):
        self.live.independent_approval = lambda base, commit, builder: {
            'job': 1, 'provider': builder, 'reviewed_sha': commit, 'approved_sha': commit}
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()

    def test_failed_merge_closes_pr_and_can_retry(self):
        self.review_mode = 'approved'
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        state_path = self.root / 'github.json'
        state = json.loads(state_path.read_text())
        state['merge_fail'] = True
        state_path.write_text(json.dumps(state))
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        state = json.loads(state_path.read_text())
        self.assertEqual(state['prs'][0]['state'], 'CLOSED')
        sup = self.live.supervisor(self.config)
        self.assertIsNone(sup.task(self.task['id']))
        sup.close()
        state['merge_fail'] = False
        state_path.write_text(json.dumps(state))
        self.assertTrue(self.live.import_proposal(self.action))

    def test_main_tasks_change_requires_a_new_commit_and_new_approval(self):
        state_path = self.root / 'github.json'
        state_path.write_text(json.dumps({'close_fail': True}))
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        first = json.loads(state_path.read_text())['prs'][0]
        self.assertEqual(first['state'], 'OPEN')
        extra = dict(self.tasks[0], id='H002', title='Another task', owned_paths=['harness/other.py'])
        (self.repo / ops.TASKS_FILE).write_text(json.dumps(self.tasks + [extra], indent=2) + '\n')
        self.git('add', ops.TASKS_FILE)
        self.git('commit', '-qm', 'another task')
        self.git('push', 'origin', 'main')
        pushes = len(self.calls('git', 'push'))
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assertEqual(len(self.calls('git', 'push')), pushes)
        self.assertEqual(self.calls('gh', 'merge'), [])
        state = json.loads(state_path.read_text())
        state['close_fail'] = False
        state_path.write_text(json.dumps(state))
        self.review_mode = 'approved'
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        second = json.loads((self.root / 'github.json').read_text())['prs'][1]
        self.assertNotEqual(first['headRefOid'], second['headRefOid'])
        self.assertEqual(first['head'], second['head'])
        self.assertEqual(second['head'], 'ops/import-' + self.sig)
        self.assertEqual(self.calls('git', 'push')[-1][-1],
                         '+' + second['headRefOid'] + ':refs/heads/' + second['head'])
        self.assert_unmerged()
        self.assertTrue(self.live.import_proposal(self.action))
        self.assertEqual(json.loads(self.git('show', 'origin/main:' + ops.TASKS_FILE)),
                         self.tasks + [extra, self.task])

    def test_open_import_pr_is_reused_after_cleanup_close_fails(self):
        state_path = self.root / 'github.json'
        state_path.write_text(json.dumps({'close_fail': True}))
        self.review_mode = 'approved'
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        first = json.loads(state_path.read_text())['prs'][0]
        self.assertEqual(first['state'], 'OPEN')
        gh = self.live.gh

        def list_before_push(*args):
            if args[:2] == ('pr', 'list') and args[args.index('--state') + 1] == 'all':
                return '[]'
            return gh(*args)

        with mock.patch.object(self.live, 'gh', side_effect=list_before_push):
            self.assertTrue(self.live.import_proposal(self.action))
        self.assertEqual(len(self.calls('gh', 'create')), 1)
        self.assertEqual(self.calls('gh', 'merge')[0][-3:],
                         ['--match-head-commit', first['headRefOid'], '--delete-branch'])

    def test_diagnosis_approval_changed_during_checks_prevents_merge(self):
        self.review_mode = 'approved'
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        state_db = str(self.root / 'state/autopilot.sqlite3')
        script = ('import sqlite3; db=sqlite3.connect(%r); '
                  'db.execute("UPDATE tasks SET approved_sha=NULL WHERE id=?", (%r,)); db.commit()'
                  % (state_db, self.tid))
        self.configure_check(script)
        with self.assertRaises(ops.OpsError):
            self.live.import_proposal(self.action)
        self.assert_unmerged()

    def test_watch_log_passing_check_merges_exact_commit(self):
        section = ops.render_section([('ops-test', 'Finding', 'Action')], T)
        number, url = self.live.publish_watch_log(section, T)
        merge = self.calls('gh', 'merge')[0]
        commit = merge[merge.index('--match-head-commit') + 1]
        self.assertEqual(self.git('show', commit + ':' + ops.WATCH_LOG),
                         ('Existing log.\n\n' + '\n\n' + section).strip())
        self.assertEqual(self.git('diff', '--name-only', self.sha, commit), ops.WATCH_LOG)
        self.assertEqual(self.review_calls, [])

    def test_public_selfhost_repo_is_never_published_to(self):
        (self.root / 'github.json').write_text(json.dumps({'public': True}))
        section = ops.render_section([('ops-test', 'Finding', 'Action')], T)
        with self.assertRaisesRegex(ops.OpsError, 'not verified private'):
            self.live.publish_watch_log(section, T)
        self.assertEqual(self.calls('git', 'push'), [])
        self.assertEqual(self.calls('gh', 'create'), [])

    def test_quiet_pass_creates_no_commit_or_pr(self):
        snap = quiet_snapshot()
        ops.apply(ops.decide(snap, {}, self.cfg), snap, {}, self.live, self.cfg, T)
        self.assertEqual(self.calls('git', 'commit-tree'), [])
        self.assertEqual(self.calls('gh'), [])



if __name__ == '__main__':
    unittest.main()
