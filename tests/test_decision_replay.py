import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

HARNESS = Path(__file__).resolve().parents[1] / 'harness'
spec = importlib.util.spec_from_file_location('decision_replay_under_test', HARNESS / 'decision_replay.py')
decision_replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(decision_replay)
core = decision_replay.load_core(HARNESS)

SHA = 'c' * 40
LAST = 'b' * 40
PRIOR = {'id': 'R1-F1', 'severity': 'major', 'file': 'src/a.py:3', 'detail': 'Score total ignores overtime.',
         'criterion': '1', 'regression': {'steps': '', 'before': '', 'after': ''}, 'status': 'unresolved'}
KEEP_OPEN = "        if missing:\n            self.event(task['id'], 'review omitted"
OWNERSHIP = "bad = path_violations(owned_check, task['owned_paths'], self.cfg.protected, wt)"
REJECT_ALL = "bad = ['%s: outside owned paths' % p for p in owned_check]"
INVALIDATE = ("        if missing:\n            raise ValueError('prior_findings must report every listed id exactly once: %s' % missing)\n"
              "            self.event(task['id'], 'review omitted")


class DecisionReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='decision-replay-unit-')
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'unit', 'repo': str(self.root / 'repo'), 'github_repo': 'owner/unit', 'base_branch': 'main',
            'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.state), 'guard': '/bin/false',
            'providers': {'codex': {'executable': '/bin/false'}, 'claude': {'executable': '/bin/false'}},
            'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False}))
        repo = self.root / 'repo'
        (repo / 'src').mkdir(parents=True)
        (repo / 'src/a.py').write_text('score = 7\n')
        (repo / 'package.json').write_text(json.dumps({'scripts': {'check': 'true'}}))
        for args in [('init', '-q'), ('add', '.'),
                     ('-c', 'user.name=Unit', '-c', 'user.email=unit@example.invalid', 'commit', '-qm', 'fixture')]:
            subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=repo, check=True, capture_output=True)
        self.built = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
        (self.root / 'tasks.json').write_text(json.dumps([
            {'id': 'T1', 'title': 'Score games', 'provider': 'codex', 'depends_on': [], 'owned_paths': ['src/'],
             'acceptance': ['Final scores include overtime.']}]))
        sup = core.Supervisor(self.config)
        sup.init()
        jd = self.state / 'jobs' / 'T1-review-2'
        jd.mkdir(parents=True)
        result = {'verdict': 'approve', 'reviewed_sha': SHA, 'summary': 'Looks fine.', 'findings': [],
                  'prior_findings': [], 'dispute_rulings': [], 'checks': [], 'lessons': []}
        (jd / 'stdout.log').write_text(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success',
                                                   'structured_output': result}))
        (jd / 'launched.json').write_text('{}')
        (jd / 'provider_exit.json').write_text('{"returncode": 0}')
        (jd / 'baseline.json').write_text(json.dumps({'head': SHA, 'status': ''}))
        (jd / 'review_context.json').write_text(json.dumps({'last_sha': LAST, 'prior': [PRIOR]}))
        sup.db.execute("INSERT INTO jobs(id,task_id,kind,provider,attempt,state,created_at) "
                       "VALUES (1,'T1','review','claude',1,'finished',1)")
        sup.db.execute("INSERT INTO jobs(id,task_id,kind,provider,attempt,state,job_dir,worktree,base_sha,candidate_sha,"
                       "created_at,started_at,finished_at,counted,decision) VALUES (2,'T1','review','claude',1,'finished',"
                       "?,?,?,?,100,100,200,1,?)", (str(jd), str(self.root / 'trees/t1-r2'), 'a' * 40, SHA,
                                                    json.dumps({'verdict': 'revise', 'findings': [PRIOR]})))
        bd = self.state / 'jobs' / 'T1-build-3'
        bd.mkdir()
        build = {'status': 'complete', 'summary': 'Overtime added.', 'checks': [], 'limitations': [], 'question': '',
                 'lessons': [], 'finding_responses': []}
        (bd / 'stdout.log').write_text(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success',
                                                   'structured_output': build}))
        (bd / 'launched.json').write_text('{}')
        (bd / 'provider_exit.json').write_text('{"returncode": 0}')
        (bd / 'precommit.json').write_text(json.dumps({'expected': SHA, 'paths': ['src/a.py'], 'checks': [], 'at': 300}))
        sup.db.execute("INSERT INTO jobs(id,task_id,kind,provider,attempt,state,job_dir,worktree,base_sha,candidate_sha,"
                       "created_at,started_at,finished_at,counted) VALUES (3,'T1','build','claude',2,'finished',?,?,?,?,"
                       "300,300,400,1)", (str(bd), str(self.root / 'trees/t1'), 'a' * 40, SHA))
        sup.db.execute("INSERT INTO events(at,task_id,message) VALUES (399,'T1',?)",
                       ('candidate %s pinned; awaiting claude review' % self.built,))
        sup.upd('T1', state='review_pending', attempt=1, review_attempt=1, candidate_sha=SHA, base_sha='a' * 40,
                punch_list=[PRIOR], review_history=[{'job': 1, 'sha': LAST, 'verdict': 'revise', 'new': 1,
                                                     'unresolved': 0, 'new_serious': 1, 'unresolved_serious': 0, 'total': 1}])
        sup.close()

    def tearDown(self):
        self.tmp.cleanup()

    def candidate_harness(self, old=KEEP_OPEN, new=INVALIDATE, filename=None):
        target = self.root / 'candidate'
        shutil.copytree(HARNESS, target, ignore=shutil.ignore_patterns('__pycache__'))
        files = [target / filename] if filename else [p for p in sorted(target.rglob('*.py')) if old in p.read_text()]
        self.assertEqual(len(files), 1)
        source = files[0].read_text()
        self.assertEqual(source.count(old), 1)
        files[0].write_text(source.replace(old, new))
        return target

    def fingerprint(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.root.rglob('*')) if p.is_file() and 'candidate' not in p.parts}

    def test_candidate_that_invalidates_omitted_punch_list_id_is_a_changed_decision(self):
        candidate = self.candidate_harness()
        report = decision_replay.replay_project(self.config, candidate, HARNESS)
        self.assertEqual(report['changed'], [{'job': 2, 'task': 'T1', 'kind': 'review',
                                              'current': {'verdict': 'revise', 'state': 'queued'},
                                              'candidate': {'verdict': 'invalid', 'state': 'review_pending'}}])
        self.assertEqual((report['current']['invalid'], report['candidate']['invalid']), (0, 1))
        self.assertTrue(report['regressions'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(decision_replay.main(['--config', str(self.config), '--harness', str(candidate),
                                                   '--baseline', str(HARNESS)]), 1)

    def test_identical_releases_report_no_changes_and_leave_source_untouched(self):
        before = self.fingerprint()
        report = decision_replay.replay_project(self.config, HARNESS, HARNESS)
        self.assertEqual(report['changed'], [])
        self.assertEqual(report['current'], report['candidate'])
        self.assertEqual((report['current']['revise'], report['current']['accepted'], report['current']['crashes']), (1, 1, 0))
        self.assertEqual(report['regressions'], [])
        self.assertEqual(report['current_matches_recorded'], 1)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(decision_replay.main(['--config', str(self.config), '--baseline', str(HARNESS)]), 0)
        self.assertEqual(self.fingerprint(), before)

    def test_replay_leaves_machine_capacity_untouched(self):
        home = self.root / 'home'
        home.mkdir()
        seeded = {'jobs': {}, 'feedback': {}, 'providers': {'claude': {'effective_limit': 1, 'recovery_limit': 4}}}
        (home / 'capacity.json').write_text(json.dumps(seeded))
        with mock.patch.dict(os.environ, {'AUTOPILOT_HOME': str(home)}):
            report = decision_replay.replay_project(self.config, HARNESS, HARNESS)
        self.assertEqual(report['current']['crashes'], 0)
        self.assertEqual([p.name for p in home.iterdir()], ['capacity.json'])
        self.assertEqual(json.loads((home / 'capacity.json').read_text()), seeded)

    def test_candidate_build_validation_rule_is_executed(self):
        report = decision_replay.replay_project(self.config, self.candidate_harness(OWNERSHIP, REJECT_ALL), HARNESS)
        self.assertEqual([(d['job'], d['current']['verdict'], d['candidate']['verdict']) for d in report['changed']],
                         [(3, 'accepted', 'rejected')])

    def test_candidate_required_check_predicate_reads_recorded_files(self):
        candidate = self.candidate_harness("not scripts.get(self.cfg.game_check[-1])",
                                           "not scripts.get('candidate-check')")
        before = self.fingerprint()
        report = decision_replay.replay_project(self.config, candidate, HARNESS)
        self.assertEqual([(d['job'], d['current']['verdict'], d['candidate']['verdict']) for d in report['changed']],
                         [(3, 'accepted', 'rejected')])
        self.assertEqual(report['candidate']['crashes'], 0)
        self.assertEqual(self.fingerprint(), before)

    def test_candidate_memory_validation_is_not_replaced_with_historical_result(self):
        candidate = self.candidate_harness('def prepare(sup, task):',
                                           "def prepare(sup, task):\n    raise ValueError('candidate memory rule')",
                                           'journal.py')
        report = decision_replay.replay_project(self.config, candidate, HARNESS)
        self.assertEqual([(d['job'], d['current']['verdict'], d['candidate']['verdict']) for d in report['changed']],
                         [(3, 'accepted', 'rejected')])
        self.assertEqual(report['candidate']['crashes'], 0)

    def test_missing_recorded_build_commit_is_unrecorded(self):
        db = sqlite3.connect(self.state / 'autopilot.sqlite3')
        db.execute('UPDATE events SET message=? WHERE at=399', ('candidate %s pinned' % ('d' * 40),))
        db.commit()
        db.close()
        report = decision_replay.replay_project(self.config, HARNESS, HARNESS)
        self.assertEqual(report['changed'], [])
        self.assertEqual((report['candidate']['unrecorded'], report['candidate']['crashes']), (1, 0))

    def test_wal_without_shm_is_copied_without_touching_source(self):
        live = self.root / 'live'
        live.mkdir()
        db = sqlite3.connect(str(live / 'autopilot.sqlite3'))
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('CREATE TABLE t(x)')
        db.execute('INSERT INTO t VALUES (7)')
        db.commit()
        source = self.root / 'source'
        source.mkdir()
        for suffix in ('', '-wal'):
            shutil.copyfile(live / ('autopilot.sqlite3' + suffix), source / ('autopilot.sqlite3' + suffix))
        db.close()
        before = {p.name: p.read_bytes() for p in source.iterdir()}
        out = self.root / 'out'
        out.mkdir()
        decision_replay.copy_database(source, out / 'copy.sqlite3')
        self.assertEqual({p.name: p.read_bytes() for p in source.iterdir()}, before)
        self.assertEqual(sqlite3.connect(str(out / 'copy.sqlite3')).execute('SELECT x FROM t').fetchall(), [(7,)])

    def test_threshold_allows_small_increases_only(self):
        base = {'jobs': 100, 'reviews': 100, 'invalid': 2, 'blocked': 1, 'crashes': 0}
        self.assertEqual(decision_replay.regressions(base, dict(base, invalid=5, blocked=4)), [])
        self.assertTrue(decision_replay.regressions(base, dict(base, invalid=6)))
        small = {'jobs': 10, 'reviews': 10, 'invalid': 0, 'blocked': 0, 'crashes': 0}
        self.assertTrue(decision_replay.regressions(small, dict(small, blocked=1)))


if __name__ == '__main__':
    unittest.main()
