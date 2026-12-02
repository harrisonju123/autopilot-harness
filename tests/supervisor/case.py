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

WAIT = float(os.environ.get('AUTOPILOT_TEST_WAIT', '240'))

spec = importlib.util.spec_from_file_location('football_autopilot', Path(__file__).resolve().parents[2] / 'harness/autopilot.py')
if spec is not None:
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)


def build_result():
    return {'status': 'complete', 'summary': 'Implemented a bounded change', 'checks': [], 'limitations': [], 'question': '',
            'lessons': [], 'finding_responses': []}


class SupervisorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='football-supervisor-unit-')
        self.root = Path(self.tmp.name)
        tmp_root = self.root / 'host-tmp'
        tmp_root.mkdir()
        tmp_alert = patch.object(runner, 'TMP_ALERT_ROOT', tmp_root)
        tmp_alert.start()
        self.addCleanup(tmp_alert.stop)
        load = patch.object(runner.capacity.os, 'getloadavg', return_value=(0, 0, 0))
        load.start()
        self.addCleanup(load.stop)
        idle = patch.object(runner.capacity, 'sample_cpu_idle', return_value=50)
        idle.start()
        self.addCleanup(idle.stop)
        self.capacity_home = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'autopilot-home')})
        self.capacity_home.start()
        self.addCleanup(self.capacity_home.stop)
        self.capacity_processes = patch.object(runner.capacity, 'process_table', return_value={
            os.getpid(): {'start': 'supervisor-start', 'command': 'unit-supervisor'}})
        self.capacity_processes.start()
        self.addCleanup(self.capacity_processes.stop)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({
            'project': 'unit', 'repo': str(self.root / 'repo'), 'github_repo': 'owner/unit',
            'base_branch': 'main', 'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'),
            'guard': '/bin/true', 'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'max_active_per_provider': 1, 'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False, 'protected_paths': ['tools/autopilot.py'],
            'claude_projects_dir': str(self.root / 'claude-projects'), 'guard_registry': str(self.root / 'registry.json'),
        }))
        (self.root / 'tasks.json').write_text(json.dumps([
            {'id': 'T1', 'title': 'A focused task', 'provider': 'codex', 'depends_on': [],
             'owned_paths': ['src/'], 'acceptance': ['A meaningful behavior works.']},
            {'id': 'T2', 'title': 'A dependent task', 'provider': 'codex', 'depends_on': ['T1'],
             'owned_paths': ['src/'], 'acceptance': ['Use the integrated behavior.']},
        ]))
        self.sup = runner.Supervisor(self.config)
        self.sup.init()
        self.work = self.root / 'work'
        self.work.mkdir()

    def tearDown(self):
        if getattr(self, 'gate', None):
            self.finish_checks(self.gate)
        self.sup.close()
        self.tmp.cleanup()

    def job(self, kind='build', state='completing', outcome=None, sha='a' * 40):
        directory = self.sup.state_dir / 'jobs' / ('unit-' + kind)
        directory.mkdir(exist_ok=True)
        provider = 'codex' if kind == 'build' else 'claude'
        self.sup.upd('T1', state='building' if kind == 'build' else 'reviewing', build_worktree=str(self.work),
                     candidate_sha=None if kind == 'build' else sha, review_attempt=0)
        cursor = self.sup.db.execute(
            'INSERT INTO jobs(task_id,kind,provider,state,job_dir,worktree,candidate_sha,created_at,outcome) '
            'VALUES (?,?,?,?,?,?,?,?,?)',
            ('T1', kind, provider, state, str(directory), str(self.work), None if kind == 'build' else sha,
             runner.now(), json.dumps(outcome or {'kind': 'ok', 'result': build_result()})))
        self.sup.db.commit()
        return self.sup.job_row(cursor.lastrowid), directory

    def private_repo(self, ignore=True):
        git, base, job = self.candidate_repo()
        self.private = self.root.resolve() / 'persistent'
        self.private.mkdir()
        (self.private / 'save.json').write_text('{"season": 4}')
        raw = json.loads(self.config.read_text())
        raw['private_data'] = {'path': str(self.private), 'mount': 'local/private', 'writable_for': ['DATA-', 'data/']}
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        if ignore:
            (self.work / '.gitignore').write_text('.runtime/\nlocal/private\n')
            git('add', '.gitignore')
            git('commit', '-qm', 'ignore private mount')
        return git, base, job

    def preflight_project(self):
        repo = self.root / 'repo'
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (repo / '.gitignore').write_text('.runtime/\n/data/private\n')
        (repo / 'package.json').write_text(json.dumps({'scripts': {'check': 'full', 'fast': 'fast'}}))
        (repo / 'package-lock.json').write_text('{}')
        git('add', '.')
        git('commit', '-qm', 'fixture')
        git('remote', 'add', 'origin', str(repo))
        self.private = self.root.resolve() / 'persistent'
        self.private.mkdir()
        (self.private / 'save').write_text('preserved')
        tools = self.root / 'tools'
        tools.mkdir()
        guard = tools / 'guard'
        guard.write_text('#!%s\n' % sys.executable + '''import json, pathlib, subprocess, sys
args = sys.argv[1:]
action = args[0]
tree = pathlib.Path(args[args.index('--path') + 1])
if action == 'create':
    repo = args[args.index('--repo') + 1]
    base = args[args.index('--base') + 1]
    tree.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', '-C', repo, 'worktree', 'add', '--detach', str(tree), base], check=True)
elif action == 'finish':
    assert not (tree / 'data/private').is_symlink()
    subprocess.run(['git', '-C', str(tree), 'worktree', 'remove', str(tree)], check=True)
print(json.dumps({'action': action, 'path': str(tree)}))
''')
        codex = tools / 'codex'
        codex.write_text('#!%s\n' % sys.executable + '''import os, sys
assert sys.argv[1] == 'sandbox'
args = sys.argv[sys.argv.index('--') + 1:]
os.execvpe(args[0], args, os.environ)
''')
        check = tools / 'fixture-check'
        check.write_text('#!%s\n' % sys.executable + '''import os, pathlib, sys
if sys.argv[1:] == ['--version']:
    print('fixture-check 1')
    sys.exit(0)
assert os.environ['CI'] == '1'
assert 'hostguard' in os.environ['BASH_ENV']
assert pathlib.Path('package.json').exists()
mode = sys.argv[1]
assert mode != 'fast'
print('ran ' + mode)
if mode == 'full' and pathlib.Path('data/private').is_symlink() and not pathlib.Path('accept-mount').exists():
    print('fixture refuses symlinked data/private')
    sys.exit(23)
''')
        for path in (guard, codex, check):
            path.chmod(0o755)
        raw = json.loads(self.config.read_text())
        raw.update(guard=str(guard), tool_paths=[str(tools)], checks=[['fixture-check', 'configured']],
                   npm='fixture-check', game_check=['fixture-check', 'full'],
                   game_check_fast=['fixture-check', 'fast'])
        raw['providers']['codex']['executable'] = str(codex)
        self.config.write_text(json.dumps(raw))
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.set_setting('environment_accepted', json.dumps(self.sup.cfg.environment()))
        return git, raw

    def mount_config(self, raw):
        raw['private_data'] = {'path': str(self.private), 'mount': 'data/private', 'writable_for': []}
        self.config.write_text(json.dumps(raw))

    def wait_for_preflight(self):
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            self.sup.reload_environment()
            if self.sup.environment_ready():
                return
            time.sleep(0.05)
        self.fail('preflight did not settle')

    def configure_worker_secrets(self, scopes=None, jobs=None):
        values = patch.object(runner, 'WORKER_SECRET_VALUES', set())
        values.start()
        self.addCleanup(values.stop)
        secret_tmp = tempfile.TemporaryDirectory(prefix='autopilot-secret-unit-', dir='/tmp')
        self.addCleanup(secret_tmp.cleanup)
        secret = Path(secret_tmp.name).resolve() / 'operator.env'
        secret.write_text('SERVICE_API_KEY=fixture-service-key-4937\n')
        secret.chmod(0o600)
        entry = {'file': str(secret), 'for': scopes if scopes is not None else ['T1', 'data/import/']}
        if jobs is not None:
            entry['jobs'] = jobs
        raw = json.loads(self.config.read_text())
        raw['worker_secrets'] = {'SERVICE_API_KEY': entry}
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        return secret, 'fixture-service-key-4937'

    def operator(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as error:
            rc = runner.main(['--config', str(self.config), *args])
        return rc, error.getvalue()

    def interventions(self):
        return [tuple(r) for r in self.sup.db.execute(
            'SELECT project, task_id, command, cause, reason FROM interventions ORDER BY id')]

    def schedule_tasks(self, *specs):
        self.sup.upd('T1', state='done')
        self.sup.upd('T2', state='done')
        tasks = [dict({'id': tid, 'title': tid, 'provider': 'codex', 'depends_on': deps,
                       'owned_paths': ['src/%s/' % tid.lower()], 'acceptance': ['Works.']}, **extra)
                 for tid, deps, extra in specs]
        (self.root / 'tasks.json').write_text(json.dumps(tasks))
        self.sup.sync_tasks(self.sup.cfg.load_tasks())
        self.sup.db.commit()

    def conflicting_candidate(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (self.work / 'src').mkdir()
        (self.work / 'src/shared.py').write_text('A = 1\nB = 2\n')
        git('add', '-A')
        git('commit', '-q', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        git('checkout', '-q', '-b', 'autopilot/t1-b1')
        (self.work / 'src/shared.py').write_text('A = 1\nB = "task"\n')
        (self.work / 'src/task.py').write_text('TASK = True\n')
        git('add', '-A')
        git('commit', '-q', '-m', 'candidate')
        candidate = git('rev-parse', 'HEAD')
        git('checkout', '-q', 'main')
        (self.work / 'src/shared.py').write_text('A = 1\nB = "main"\n')
        git('add', '-A')
        git('commit', '-q', '-m', 'main moved')
        main = git('rev-parse', 'HEAD')
        git('update-ref', 'refs/remotes/origin/main', main)
        git('checkout', '-q', 'autopilot/t1-b1')
        self.sup.cfg.repo = self.work
        self.sup.upd('T1', state='integrating', attempt=3, integration_attempt=0, build_worktree=str(self.work),
                     branch='autopilot/t1-b1', base_sha=base, candidate_sha=candidate, reviewed_sha=candidate,
                     approved_sha=candidate, last_review_result={'verdict': 'approve', 'reviewed_sha': candidate,
                                                                 'summary': 'ok', 'findings': [], 'checks': []})
        return git, base, candidate, main

    def complete_build(self, jid):
        self.sup.job_upd(jid, state='completing', outcome={'kind': 'ok', 'result': build_result()})
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            self.sup.reconcile_jobs()

    def write_tasks(self, tasks):
        (self.root / 'tasks.json').write_text(json.dumps(tasks))

    def rejection_events(self, sup=None):
        return [(e['task_id'], e['message']) for e in (sup or self.sup).db.execute(
            "SELECT task_id, message FROM events WHERE message LIKE 'BLOCKED: task %' ORDER BY id")]

    def live_claude_job(self, idle_seconds):
        job, directory = self.job(kind='review', state='running')
        start = runner.now() - 3000
        self.sup.job_upd(job['id'], pid=111, proc_start='outer', started_at=start)
        runner.write_json(directory / 'provider.json', {'pid': 222, 'start': 'inner'})
        (directory / 'stdout.log').write_bytes(b'')
        os.utime(directory / 'stdout.log', (start, start))
        encoded = ''.join(c if c.isalnum() else '-' for c in str(self.work))
        transcripts = self.root / 'claude-projects' / encoded
        transcripts.mkdir(parents=True)
        (transcripts / 'older.jsonl').write_text('TRANSCRIPT-SECRET old\n')
        os.utime(transcripts / 'older.jsonl', (start, start))
        (transcripts / 'session.jsonl').write_text('TRANSCRIPT-SECRET newest\n')
        stamp = runner.now() - idle_seconds
        os.utime(transcripts / 'session.jsonl', (stamp, stamp))
        return self.sup.job_row(job['id']), directory

    def sample(self, cpu):
        table = {111: (1, 111, 0.5), 222: (111, 111, cpu), 333: (222, 444, 2.0), 999: (1, 999, 50.0)}
        self.sup._activity_next = 0
        with patch.object(runner, 'process_table', return_value=table), \
                patch.object(runner, 'proc_alive', side_effect=lambda pid, start: pid in (111, 222)):
            self.sup.observe_activity()

    def repair_git(self, directory, *args):
        return subprocess.run(['git', '-C', str(directory), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def repair_repo(self, conflict=False):
        repo = self.sup.cfg.repo
        repo.mkdir()
        self.repair_git(repo, 'init', '-b', 'main')
        self.repair_git(repo, 'config', 'user.name', 'Unit Test')
        self.repair_git(repo, 'config', 'user.email', 'unit@example.invalid')
        (repo / 'src').mkdir()
        (repo / 'tools').mkdir()
        (repo / 'src/value.py').write_text('VALUE = 1\n')
        (repo / 'tools/autopilot.py').write_text('MAIN = 1\n')
        self.repair_git(repo, 'add', '-A')
        self.repair_git(repo, 'commit', '-m', 'base')
        base = self.repair_git(repo, 'rev-parse', 'HEAD')
        self.repair_git(repo, 'remote', 'add', 'origin', str(repo))
        self.repair_git(repo, 'worktree', 'add', '--detach', str(self.work), base)
        (self.work / 'src/value.py').write_text('VALUE = 2\n')
        self.repair_git(self.work, 'commit', '-am', 'candidate')
        candidate = self.repair_git(self.work, 'rev-parse', 'HEAD')
        path = 'src/value.py' if conflict else 'tools/autopilot.py'
        (repo / path).write_text('MAIN = 2\n')
        self.repair_git(repo, 'commit', '-am', 'main advanced')
        main = self.repair_git(repo, 'rev-parse', 'HEAD')
        self.sup.upd('T1', build_worktree=str(self.work), base_sha=base, candidate_sha=candidate,
                     reviewed_sha=candidate, approved_sha=candidate,
                     findings=[{'severity': 'major', 'file': 'src/value.py', 'detail': 'Repair the value'}])
        self.sup.cfg.game_check = None
        return base, candidate, main

    def launch_synced_build(self):
        self.sup.launch_build(self.sup.task('T1'))
        if self.sup.active_check('T1'):
            self.drain_main_sync()
            if self.sup.task('T1')['state'] == 'queued':
                self.sup.launch_build(self.sup.task('T1'))

    def drain_main_sync(self):
        deadline = time.monotonic() + WAIT
        while self.sup.active_check('T1'):
            self.sup.reconcile_checks()
            if time.monotonic() >= deadline:
                self.fail('continuous main sync did not finish')
            time.sleep(0.02)

    def reject(self, provider, findings, failures=None, verdict='revise', attempt=None):
        sha = 'a' * 40
        job, directory = self.job(kind='review')
        self.sup.job_upd(job['id'], provider=provider)
        task = self.sup.task('T1')
        self.sup.upd('T1', base_sha='b' * 40, attempt=self.sup.cfg.max_attempts if attempt is None else attempt,
                     failures=failures or task['failures'] or [])
        prior = self.sup.review_context(self.sup.task('T1'))['prior']
        findings = [dict(f, criterion='1', regression={'steps': 'Run the failing fixture on each SHA.',
                    'before': 'Previous candidate passes.', 'after': 'Candidate fails.'}) for f in findings]
        review = {'verdict': verdict, 'reviewed_sha': sha, 'summary': 'Rejected', 'findings': findings, 'checks': [],
                  'lessons': [], 'prior_findings': [
                      {'id': f['id'], 'status': 'resolved', 'evidence': 'Verified prior defect fixed.'} for f in prior]}
        self.sup.job_upd(job['id'], outcome={'kind': 'ok', 'result': review})
        runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
        with patch.object(self.sup, 'git', return_value=sha), patch.object(self.sup, 'tree_status', return_value=''),\
                patch.object(self.sup, 'guard_finish'):
            self.sup.finish_review(self.sup.job_row(job['id']), self.sup.task('T1'), {'kind': 'ok', 'result': review}, directory)
        return self.sup.task('T1')

    def escalation_events(self):
        return self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'escalated to %'").fetchall()

    def convergent_review(self, findings, prior=None, verdict='revise', diff='', rulings=(), candidate='a' * 40, human=()):
        job, directory = self.job(kind='review', sha=candidate)
        self.sup.upd('T1', base_sha='b' * 40, attempt=1)
        context = self.sup.review_context(self.sup.task('T1'))
        runner.write_json(directory / 'review_context.json', context)
        result = {'verdict': verdict, 'reviewed_sha': job['candidate_sha'], 'summary': 'Fixture review',
                  'findings': findings, 'checks': [], 'lessons': [], 'dispute_rulings': list(rulings),
                  'human_verification': list(human),
                  'prior_findings': prior if prior is not None else [
                      {'id': f['id'], 'status': 'resolved', 'evidence': 'Verified the candidate fixes the prior behavior.'}
                      for f in context['prior']]}
        runner.validate_schema(result, runner.REVIEW_SCHEMA)
        self.sup.job_upd(job['id'], outcome={'kind': 'ok', 'result': result})
        runner.write_json(directory / 'baseline.json', {'status': ''})
        def git(cwd, *args, **kwargs):
            return diff if 'diff' in args else job['candidate_sha']
        with patch.object(self.sup, 'git', side_effect=git), patch.object(self.sup, 'tree_status', return_value=''), \
                patch.object(self.sup, 'guard_finish'):
            self.sup.finish_review(job, self.sup.task('T1'), {'kind': 'ok', 'result': result}, directory)
        return self.sup.task('T1')

    def finding(self, detail='Candidate loses a saved value', file='src/state.py:8', criterion='1', regression=None):
        return {'severity': 'major', 'file': file, 'detail': detail, 'criterion': criterion,
                'regression': regression or {'steps': '', 'before': '', 'after': ''}}

    def repair_task(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (self.work / 'src').mkdir()
        (self.work / 'src/state.py').write_text('VALUE = 1\n')
        git('add', '-A')
        git('commit', '-q', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        (self.work / 'src/state.py').write_text('VALUE = 2\n')
        git('commit', '-q', '-am', 'candidate')
        previous = git('rev-parse', 'HEAD')
        finding = dict(self.finding(), id='R9-F1', status='unresolved')
        self.sup.upd('T1', state='queued', attempt=1, build_worktree=str(self.work), branch='autopilot/t1-b1',
                     base_sha=base, candidate_sha=previous, reviewed_sha=previous, findings=[finding],
                     punch_list=[finding], review_history=[{'job': 9, 'sha': previous, 'verdict': 'revise', 'new': 1,
                                                            'unresolved': 0, 'total': 1}])
        return git, base, previous

    def launch_repair(self):
        with patch.object(self.sup, 'fetch', return_value=self.sup.task('T1')['base_sha']), \
                patch.object(self.sup, 'spawn', return_value=4242):
            self.sup.launch_build(self.sup.task('T1'))
        return self.sup.db.execute("SELECT * FROM jobs WHERE kind='build' ORDER BY id DESC").fetchone()

    def finish_repair(self, job, responses):
        self.sup.job_upd(job['id'], state='completing',
                         outcome={'kind': 'ok', 'result': dict(build_result(), finding_responses=responses)})
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            self.sup.reconcile_jobs()
        return self.sup.task('T1')

    def dispute(self, finding_id, candidate, argument, job=1):
        self.sup.upd('T1', repair={'job': job, 'from': 'c' * 40, 'to': candidate, 'lines': 4, 'limit': 200, 'findings': 1,
                                   'exceeded': False, 'responses': [{'id': finding_id, 'action': 'disputed', 'evidence': argument}]})

    def candidate_repo(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (self.work / '.gitignore').write_text('.runtime/\n')
        git('add', '.gitignore')
        git('commit', '-q', '--allow-empty', '-m', 'base')
        base = git('rev-parse', 'HEAD')
        (self.work / 'src').mkdir()
        (self.work / 'src/value.py').write_text('VALUE = 1\n')
        job, directory = self.job()
        self.sup.upd('T1', base_sha=base, attempt=0)
        return git, base, job

    def gated_check(self):
        gate = self.root / 'release-checks'
        script = 'import os, sys, time\nend = time.time() + 60\nwhile not os.path.exists(sys.argv[1]) and time.time() < end:\n    time.sleep(0.05)'
        self.sup.cfg.checks = [[sys.executable, '-c', script, str(gate)]]
        self.gate = gate
        return gate

    def finish_checks(self, gate):
        gate.touch()
        deadline = time.time() + WAIT
        while time.time() < deadline:
            pids = [r[0] for r in self.sup.db.execute("SELECT pid FROM checks WHERE state='running' AND pid IS NOT NULL")]
            if not any(runner.proc_alive(pid, None) for pid in pids):
                return
            time.sleep(0.05)

    def wait_for_check(self, sup):
        deadline = time.time() + WAIT
        while time.time() < deadline:
            sup.reconcile_checks()
            row = sup.db.execute('SELECT * FROM checks ORDER BY id DESC LIMIT 1').fetchone()
            if row['state'] != 'running':
                return dict(row)
            time.sleep(0.05)
        self.fail('check job did not finish')

    def attribution_fixture(self, mode, kind='validate'):
        git, base, job = self.candidate_repo()
        marker = self.root / 'candidate-runs'
        script = (
            'from pathlib import Path; import sys\n'
            'candidate = Path("src/value.py").exists()\n'
            'marker = Path(sys.argv[2])\n'
            'runs = int(marker.read_text()) if marker.exists() else 0\n'
            'if candidate: marker.write_text(str(runs + 1))\n'
            'bad = (sys.argv[1] == "base" and not Path("fixed").exists()) or (candidate and (sys.argv[1] == "candidate" or runs == 0))\n'
            'if bad: print("FAIL: test_clock (suite.Clock)"); print("x" * 4000)\n'
            'sys.exit(1 if bad else 0)\n')
        command = [sys.executable, '-c', script, mode, str(marker)]
        self.sup.cfg.checks = [command]
        self.sup.cfg.game_check = None
        if kind != 'validate':
            git('add', 'src/value.py')
            git('commit', '-qm', 'candidate')
            sha = git('rev-parse', 'HEAD')
            self.sup.job_upd(job['id'], state='finished')
            self.sup.upd('T1', state='integrating', candidate_sha=sha, approved_sha=sha, reviewed_sha=sha,
                         approved_at=runner.now())
        trees = []
        def tree(task, suffix):
            wt = self.root / ('probe-%d' % len(trees))
            trees.append(wt)
            subprocess.check_call(['git', '-C', str(self.work), 'worktree', 'add', '--quiet', '--detach', str(wt), base])
            return str(wt), 'unit-probe-%d' % len(trees)
        return git, base, job, command, tree

    def drive_attribution(self, job, kind='validate'):
        deadline = time.monotonic() + WAIT
        result = None
        while time.monotonic() < deadline:
            self.sup.reconcile_checks()
            task = self.sup.task('T1')
            if kind == 'validate':
                self.sup.process_completion(self.sup.job_row(job['id']), task, Path(job['job_dir']))
                if self.sup.job_row(job['id'])['state'] == 'finished':
                    return task
            else:
                key = task['base_sha'] + ':' + task['candidate_sha'] if kind == 'carry' else task['candidate_sha']
                result = self.sup.run_checks(task, kind, key, str(self.work))
                if result is not None:
                    return result
            time.sleep(0.02)
        self.fail('attribution did not settle')

    def worker_question(self, question, attempt=1, summary=None):
        job, _ = self.job()
        self.sup.upd('T1', attempt=attempt, base_sha='b' * 40, candidate_sha='c' * 40, reviewed_sha='c' * 40,
                     owned_paths=['src/'], acceptance=['A meaningful behavior works.'])
        result = dict(build_result(), status='blocked', question=question)
        if summary:
            result['summary'] = summary
        self.sup.finish_build(self.sup.job_row(job['id']), self.sup.task('T1'), {'kind': 'ok', 'result': result})
        return self.sup.task('T1')

    def last_event(self):
        return self.sup.db.execute('SELECT message FROM events ORDER BY id DESC LIMIT 1').fetchone()['message']

    def descendant_command(self, ignore_term=False):
        marker = self.root / 'descendant.pid'
        gate = self.root / 'release-checks'
        child = ('import os, signal, sys, time\n'
                 + ('signal.signal(signal.SIGTERM, signal.SIG_IGN)\n' if ignore_term else '')
                 + 'open(sys.argv[1], "w").write(str(os.getpid()))\nend = time.time() + 60\n'
                 'while not os.path.exists(sys.argv[2]) and time.time() < end:\n    time.sleep(0.05)')
        leader = ('import os, subprocess, sys, time\nsubprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2], sys.argv[3]])\n'
                  'end = time.time() + 60\nwhile not os.path.exists(sys.argv[2]) and time.time() < end:\n    time.sleep(0.05)\n'
                  'while not os.path.exists(sys.argv[3]) and time.time() < end:\n    time.sleep(0.05)')
        self.gate = gate
        self.addCleanup(self.kill_descendant, marker)
        return [sys.executable, '-c', leader, child, str(marker), str(gate)], marker

    def kill_descendant(self, marker):
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(marker.read_text()), signal.SIGKILL)

    def wait_for(self, predicate):
        deadline = time.time() + WAIT
        while not predicate() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(predicate())

    def scratch_tree(self, name):
        tree = self.root / 'trees' / name
        tree.mkdir(parents=True)
        def git(*args):
            return subprocess.check_output(['git', '-C', str(tree), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (tree / '.gitignore').write_text('.runtime/\ndata/private/\n.linked\n.cache/*\n!.cache/precious\n')
        (tree / 'notes').mkdir()
        (tree / 'notes/keep.md').write_text('tracked\n')
        git('add', '.')
        git('commit', '-q', '-m', 'base')
        for rel in ('.runtime/npm-cache/blob', '.runtime/check.log', 'data/private/save.json',
                    '.cache/blob', '.cache/precious'):
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (tree / rel).write_text('scratch\n')
        outside = self.root / 'outside' / name
        outside.mkdir(parents=True)
        (outside / 'precious').write_text('keep\n')
        (tree / '.linked').symlink_to(outside)
        return tree, outside

    def finish_merged(self, build, review):
        sha = 'a' * 40
        pr = {'number': 7, 'state': 'MERGED', 'headRefOid': sha, 'baseRefName': 'main', 'mergeCommit': {'oid': 'b' * 40}}
        self.sup.upd('T1', state='integrating', approved_sha=sha, build_worktree=str(build),
                     retained=[{'path': str(review), 'reason': 'review finished'}])
        finished = []
        def guard(*args):
            if args[0] == 'finish':
                finished.append((args[2], (Path(args[2]) / '.runtime').exists()))
            return 0, 'local_ignored_files', ''
        with patch.object(self.sup, 'gh', return_value=(0, json.dumps(pr), '')), patch.object(self.sup, 'fetch'), \
                patch.object(self.sup, 'is_ancestor', return_value=True), \
                patch.object(self.sup, 'guard_call', side_effect=guard):
            self.sup.verify_and_done(self.sup.task('T1'), pr)
        return finished

    def output_trees(self, *names, owners=None):
        repo = self.root / 'repo'
        def git(cwd, *args):
            return subprocess.check_output(['git', '-C', str(cwd), *args], text=True).strip()
        repo.mkdir()
        git(repo, 'init', '-q', '-b', 'main')
        git(repo, 'config', 'user.name', 'Unit Test')
        git(repo, 'config', 'user.email', 'unit@example.invalid')
        (repo / '.gitignore').write_text('dist/\nnode_modules/\n.runtime/\ndata/private/\n')
        (repo / 'src').mkdir()
        (repo / 'src/app.js').write_text('tracked\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-q', '-m', 'base')
        registry, trees = {}, []
        for name in names:
            tree = self.root / 'trees' / name
            git(repo, 'worktree', 'add', '-q', '-b', 'autopilot/' + name, str(tree))
            for rel in ('dist/index.html', 'node_modules/pkg/index.js', '.runtime/check.log', 'data/private/save.json'):
                (tree / rel).parent.mkdir(parents=True, exist_ok=True)
                (tree / rel).write_text('output\n')
            owner = (owners or {}).get(name, self.sup.cfg.owner)
            registry[str(tree)] = {'path': str(tree), 'owner': owner, 'task': 'T1', 'disposition': 'local_ignored_files',
                                   'finished_at': '2026-11-30T12:00:00Z'}
            trees.append(tree)
        for rel in ('dist/index.html', 'node_modules/pkg/index.js'):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text('output\n')
        registry[str(repo)] = {'path': str(repo), 'owner': self.sup.cfg.owner, 'task': 'T1', 'disposition': 'local_ignored_files'}
        self.sup.cfg.guard_registry.write_text(json.dumps(registry))
        (self.root / 'private').mkdir()
        raw = json.loads(self.config.read_text())
        raw['private_data'] = {'path': str(self.root / 'private'), 'mount': 'data/private', 'writable_for': [], 'mount_for': []}
        self.config.write_text(json.dumps(raw))
        self.sup.cfg.private_data = runner.Config(self.config).private_data
        return repo, trees

    def finish_scoped_build(self, extensions=None):
        job, directory = self.job(outcome={'kind': 'ok', 'result': dict(
            build_result(), **({} if extensions is None else {'scope_extensions': extensions}))})
        runner.write_json(directory / 'schema.json', runner.BUILD_SCHEMA if extensions is None else runner.DECLARED_BUILD_SCHEMA)
        with patch.object(self.sup, 'run_checks', return_value=(True, [])):
            self.sup.reconcile_jobs()
        return job, self.sup.task('T1')
