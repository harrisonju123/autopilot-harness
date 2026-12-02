from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

HARNESS = Path(__file__).absolute().parent
AUTOPILOT_HOME = Path(os.environ.get('AUTOPILOT_HOME', Path.home() / 'Library/Application Support/Autopilot'))
READ_ONLY_GIT = ('show', 'diff', 'rev-parse', 'cat-file', 'merge-base', 'rev-list', 'log', 'ls-tree')
VALIDATION_KINDS = ('plan_validation', 'uncertain', 'empty_patch', 'ownership', 'unresolved_conflict', 'required_check',
                    'memory_validation', 'timeout', 'environment', 'checks_failed', 'checks_mutated')
COUNTED_VERDICTS = ('approve', 'revise', 'invalid', 'accepted', 'rejected', 'invalid_build', 'unrecorded')
MAX_RATE_INCREASE = 0.05
MAX_JOB_INCREASE = 3
PINNED_RE = re.compile(r'^candidate ([0-9a-f]{40}) pinned')
CHECK_FAILURES = ('checks_failed', 'timeout', 'environment')
REPLAY_COMMIT = 'f' * 40
FAILURE_RE = re.compile(r'^failure (\w+): (.*)$', re.S)
FINDING_JOB_RE = re.compile(r'^R(\d+)-F\d+$')


class ReplayRefused(BaseException):
    pass


class ReplayGap(BaseException):
    pass


class ReplayConnection(sqlite3.Connection):
    def commit(self):
        pass


def load_core(harness_dir):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location('autopilot_decision_replay_loader', HARNESS / 'replay.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.load_core(harness_dir)


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def loads(value, default=None):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def copy_database(state_dir, target):
    source = Path(state_dir) / 'autopilot.sqlite3'
    if not source.is_file():
        raise FileNotFoundError('no state database at %s' % source)
    stage = Path(tempfile.mkdtemp(prefix='stage-', dir=Path(target).parent))
    files = [(Path(str(source) + suffix), stage / ('autopilot.sqlite3' + suffix)) for suffix in ('', '-wal')]
    for _ in range(5):
        before = [stat_key(path) for path, _ in files]
        for path, copy in files:
            copy.unlink(missing_ok=True)
            if path.is_file():
                shutil.copyfile(path, copy)
        if [stat_key(path) for path, _ in files] == before:
            break
    else:
        raise RuntimeError('state database kept changing while it was copied: %s' % source)
    src = sqlite3.connect(str(stage / 'autopilot.sqlite3'))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
        dst.execute('PRAGMA journal_mode=DELETE')
    finally:
        src.close()
        dst.close()
        shutil.rmtree(stage, ignore_errors=True)


def stat_key(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def epoch(text):
    try:
        return time.mktime(time.strptime(str(text), '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return None


def finding_job(finding):
    match = FINDING_JOB_RE.match(str(finding.get('id') or ''))
    return int(match[1]) if match else None


class Evidence:
    def __init__(self, db_path):
        self.db = sqlite3.connect('file:%s?mode=ro' % urllib.parse.quote(str(db_path)), uri=True)
        self.db.row_factory = sqlite3.Row
        self.tasks = {r['id']: dict(r) for r in self.db.execute('SELECT * FROM tasks')}
        self.jobs = [dict(r) for r in self.db.execute('SELECT * FROM jobs ORDER BY id')]

    def close(self):
        self.db.close()

    def replayable(self, limit=None):
        rows = [j for j in self.jobs if j['finished_at'] is not None and j['state'] != 'orphaned'
                and j['kind'] in ('build', 'review') and j['task_id'] in self.tasks
                and j['job_dir'] and Path(j['job_dir']).is_dir()]
        return rows[-limit:] if limit else rows

    def window(self, job):
        start = job['started_at'] or job['created_at'] or 0
        end = (job['finished_at'] or start) + 1
        return start, end

    def events(self, job):
        start, end = self.window(job)
        return [r['message'] or '' for r in self.db.execute(
            'SELECT message FROM events WHERE task_id=? AND at>=? AND at<=? ORDER BY id', (job['task_id'], start, end))]

    def failure_detail(self, job, kind, fallback):
        start, end = self.window(job)
        for failure in reversed(loads(self.tasks[job['task_id']]['failures'], []) or []):
            at = epoch(failure.get('at')) if isinstance(failure, dict) else None
            if at is not None and failure.get('kind') == kind and int(start) <= at <= end:
                return str(failure.get('detail') or fallback)
        return fallback

    def build_inputs(self, job, jd):
        precommit = read_json(Path(jd) / 'precommit.json') or {}
        paths = precommit.get('paths', (read_json(Path(jd) / 'check-baseline.json') or {}).get('paths'))
        for message in self.events(job):
            pinned = PINNED_RE.match(message)
            if pinned:
                return {'kind': None, 'detail': None, 'sha': pinned[1], 'checks': precommit.get('checks') or [],
                        'paths': precommit.get('paths') or []}
            failed = FAILURE_RE.match(message)
            if failed and failed[1] in VALIDATION_KINDS:
                kind, detail = failed[1], self.failure_detail(job, failed[1], failed[2])
                if kind == 'ownership':
                    paths = sorted(set(paths or []) | {line.rsplit(': ', 1)[0] for line in detail.splitlines()[1:]})
                elif kind == 'empty_patch' and 'relative to base' in detail:
                    paths = []
                checks = loads(detail) if kind in CHECK_FAILURES else None
                return {'kind': kind, 'detail': detail, 'sha': None, 'paths': paths,
                        'checks': checks if isinstance(checks, list) else None}
        return {'kind': None, 'detail': None, 'sha': None, 'checks': None, 'paths': paths}

    def response_only(self, job):
        return any(m.startswith('repair job %d changed no code' % job['id']) for m in self.events(job))

    def review_tree(self, job, jd):
        baseline = read_json(Path(jd) / 'baseline.json') or {}
        head, status = baseline.get('head') or job['candidate_sha'], baseline.get('status') or ''
        for message in self.events(job):
            failed = FAILURE_RE.match(message)
            if not failed or failed[1] != 'invalid_review':
                continue
            detail = self.failure_detail(job, 'invalid_review', failed[2])
            if 'reviewer modified the review worktree' in detail:
                status += ' M replay-recorded-modification\n'
            moved = re.search(r'review tree HEAD moved to (\S+)', detail)
            if moved:
                head = moved[1]
        return head, status

    def conflict(self, job, task):
        final = loads(task['conflict'])
        if job['kind'] != 'build':
            return None
        if isinstance(final, dict) and final.get('job') == job['id']:
            return dict(final, state='merging')
        for message in self.events(job):
            match = re.match(r'conflict-resolution build job %d launched \(\S+ merging main (\w+)' % job['id'], message)
            if match:
                return {'state': 'merging', 'job': job['id'], 'main': match[1], 'candidate': job['candidate_sha'],
                        'failed': 0, 'files': []}
        return None

    def snapshot(self, job, jd):
        task = self.tasks[job['task_id']]
        earlier = [j for j in self.jobs if j['task_id'] == job['task_id'] and j['id'] < job['id']]
        builds = [j for j in earlier if j['kind'] == 'build' and j['finished_at'] is not None]
        created = job['created_at'] or job['started_at'] or 0
        escalation = loads(task['escalation'])
        if not isinstance(escalation, dict) or (escalation.get('at') or 0) > created:
            escalation = None
        else:
            escalation = dict(escalation, outcome='pending', outcome_at=None)
        conflict = self.conflict(job, task)
        if job['kind'] == 'build':
            provider = job['provider']
            attempt = (job['attempt'] or 0) if conflict else max(0, (job['attempt'] or 1) - 1)
            review_attempt = 0
        else:
            provider = builds[-1]['provider'] if builds else task['provider']
            attempt = (builds[-1]['attempt'] or 0) if builds else (task['attempt'] or 0)
            review_attempt = max(0, (job['attempt'] or 1) - 1)
        start = int(job['started_at'] or created)
        failures = [f for f in loads(task['failures'], []) or []
                    if isinstance(f, dict) and (epoch(f.get('at')) or float('inf')) < start]
        history = [c for c in loads(task['review_history'], []) or []
                   if isinstance(c, dict) and (c.get('job') or float('inf')) < job['id']]
        final_punch = [f for f in loads(task['punch_list'], []) or []
                       if isinstance(f, dict) and (finding_job(f) or float('inf')) < job['id']]
        context = read_json(Path(jd) / 'review_context.json') if job['kind'] == 'review' else None
        if isinstance(context, dict):
            prior = [dict(f) for f in context.get('prior') or [] if isinstance(f, dict)]
            ids = {f.get('id') for f in prior}
            punch = prior + [dict(f, status='resolved' if f.get('status') == 'unresolved' else f.get('status'))
                             for f in final_punch if f.get('id') not in ids]
        else:
            punch = [dict(f) for f in final_punch]
        repair = loads(task['repair'])
        if not (job['kind'] == 'review' and isinstance(repair, dict) and (repair.get('job') or float('inf')) < job['id']
                and repair.get('to') == job['candidate_sha']):
            repair = None
        return {'state': 'building' if job['kind'] == 'build' else 'reviewing', 'provider': provider,
                'attempt': attempt, 'review_attempt': review_attempt, 'infra_failures': 0,
                'base_sha': job['base_sha'], 'candidate_sha': job['candidate_sha'], 'reviewed_sha': None,
                'approved_sha': None, 'question': None, 'hold_reason': None, 'cooldown_until': 0,
                'failures': failures, 'findings': [], 'review_history': history, 'punch_list': punch,
                'escalation': escalation, 'conflict': conflict, 'repair': repair}


class Sandbox:
    def __init__(self, core, config_path, db_source, scratch):
        self.core = core
        self.scratch = Path(scratch)
        state = self.scratch / 'state'
        (state / 'jobs').mkdir(parents=True)
        shutil.copyfile(db_source, state / 'autopilot.sqlite3')
        raw = json.loads(Path(config_path).read_text())
        tasks_file = (Path(config_path).resolve().parent / raw.get('tasks_file', 'tasks.json')).resolve()
        raw.update(state_dir=str(state), tasks_file=str(tasks_file))
        config = self.scratch / 'config.json'
        config.write_text(json.dumps(raw))
        self.trees = self.scratch / 'trees'
        self.trees.mkdir()
        core.run_cmd = self.refuse('run_cmd')
        sup = core.Supervisor(config)
        sup.capacity = core.capacity.Capacity(home=self.scratch / 'capacity')
        sup.open_db()
        sup.db.close()
        sup.db = sqlite3.connect(str(state / 'autopilot.sqlite3'), timeout=30, factory=ReplayConnection)
        sup.db.row_factory = sqlite3.Row
        self.repo = sup.cfg.repo
        self.head, self.status, self.build, self.build_tree, self.prints = None, '', None, None, 0
        self.release_validate = sup.validate_and_commit
        sup.git = self.git
        sup.tree_status = lambda wt: self.status
        sup.validate_and_commit = self.validate
        sup.run_checks = self.checks
        sup.fingerprint = self.fingerprint
        sup.toolchain_problems = self.toolchain_problems
        sup.guard_finish = lambda *a, **k: None
        for name in ('guard_call', 'gh', 'fetch', 'spawn', 'spawn_check', 'start_check', 'new_tree'):
            setattr(sup, name, self.refuse(name))
        self.sup = sup

    def refuse(self, name):
        def refused(*args, **kwargs):
            raise ReplayRefused('decision replay refused %s' % name)
        return refused

    def git(self, cwd, *args, check=True, timeout=600):
        i = 0
        while i + 1 < len(args) and args[i] == '-c':
            i += 2
        sub = args[i] if i < len(args) else ''
        if self.build is not None and Path(cwd).resolve() == self.build_tree:
            rc, out, err = self.build_git(sub, args[i + 1:])
        elif sub not in READ_ONLY_GIT:
            raise ReplayRefused('decision replay refused git %s' % sub)
        elif sub == 'rev-parse' and tuple(args[i + 1:]) == ('HEAD',) and Path(cwd).resolve() != self.repo:
            rc, out, err = (0, self.head + '\n', '') if self.head else (128, '', 'no recorded HEAD')
        elif not self.repo.is_dir():
            rc, out, err = 128, '', 'repository %s missing' % self.repo
        else:
            env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1')
            try:
                p = subprocess.run([self.sup.cfg.git, '-c', 'core.hooksPath=/dev/null', *map(str, args)], cwd=str(self.repo),
                                   env=env, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
                rc, out, err = p.returncode, p.stdout, p.stderr
            except (OSError, subprocess.TimeoutExpired) as exc:
                rc, out, err = 127, '', str(exc)
        if check and rc != 0:
            raise self.core.SupervisorError('git %s failed (%s): %s' % (' '.join(map(str, args[:3])), rc, (err or out)[:500]))
        return out if check else (rc, out, err)

    def build_git(self, sub, rest):
        conflict = self.snap.get('conflict') or {}
        if sub in ('cat-file', 'show', 'ls-tree'):
            return self.git(self.repo, sub, *rest, check=False)
        if sub == 'rev-parse' and 'MERGE_HEAD' in rest:
            return (0, conflict['main'] + '\n', '') if conflict.get('main') else (1, '', '')
        if sub == 'rev-parse':
            return 0, self.head + '\n', ''
        if sub == 'diff':
            if self.build['paths'] is None:
                raise ReplayGap('changed paths of the build were not recorded')
            return 0, ''.join(p + '\0' for p in self.build['paths']), ''
        if sub == 'commit':
            self.head = self.build['sha'] or REPLAY_COMMIT
        if sub == 'rev-list':
            return 0, '%s %s %s\n' % (self.head, self.snap['candidate_sha'], conflict.get('main')), ''
        if sub in ('add', 'commit', 'ls-files'):
            return 0, '', ''
        raise ReplayRefused('decision replay refused build-tree git %s' % sub)

    def recorded(self, kind):
        return self.build['detail'] if self.build and self.build['kind'] == kind else None

    def validate(self, task, jd, job_id):
        self.restore_tree(task['build_worktree'])
        return self.release_validate(task, jd, job_id)

    def restore_tree(self, tree):
        sha = self.build['sha']
        if not sha:
            raise ReplayGap('pre-validation build file contents were not recorded')
        rc, listing, err = self.git(self.repo, 'ls-tree', '-rz', '--full-tree', sha, check=False)
        if rc:
            raise ReplayGap('recorded build commit is unavailable locally: %s' % sha)
        entries = []
        root = Path(tree).resolve()
        for row in filter(None, listing.split('\0')):
            metadata, path = row.split('\t', 1)
            mode, kind, oid = metadata.split()
            if kind != 'blob' or not self.core.journal.safe_path(path):
                raise ReplayGap('unsupported recorded tree entry: %s' % path)
            entries.append((mode, oid, root / path))
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1')
        result = subprocess.run([self.sup.cfg.git, '-c', 'core.hooksPath=/dev/null', 'cat-file', '--batch'],
                                cwd=str(self.repo), env=env, input=''.join(oid + '\n' for _, oid, _ in entries).encode(),
                                capture_output=True, timeout=600)
        if result.returncode:
            raise ReplayGap('recorded build blobs are unavailable locally')
        blobs = io.BytesIO(result.stdout)
        links = []
        for mode, oid, path in entries:
            header = blobs.readline().split()
            if len(header) != 3 or header[:2] != [oid.encode(), b'blob']:
                raise ReplayGap('recorded build blob is missing: %s' % oid)
            content = blobs.read(int(header[2]))
            if blobs.read(1) != b'\n':
                raise ReplayGap('incomplete recorded build blob: %s' % oid)
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == '120000':
                target = os.fsdecode(content)
                if not (path.parent / target).resolve().is_relative_to(root):
                    raise ReplayGap('recorded symlink escapes replay tree: %s' % path.relative_to(root))
                links.append((path, target))
            else:
                path.write_bytes(content)
                path.chmod(0o755 if mode == '100755' else 0o644)
        for path, target in links:
            path.symlink_to(target)
        for path, _ in links:
            if not path.resolve().is_relative_to(root):
                raise ReplayGap('recorded symlink chain escapes replay tree: %s' % path.relative_to(root))

    def checks(self, task, kind, key, *args, **kwargs):
        if kind != 'validate':
            raise ReplayRefused('decision replay refused %s checks' % kind)
        if self.build['checks'] is None:
            raise ReplayGap('supervisor check results were not recorded')
        return self.build['kind'] not in CHECK_FAILURES, self.build['checks']

    def fingerprint(self, wt, paths):
        self.prints += 1
        state = 'replay-mutated' if self.prints > 1 and self.recorded('checks_mutated') is not None else 'replay-recorded'
        return dict.fromkeys(paths, state)

    def toolchain_problems(self):
        return [self.build['detail']] if self.recorded('environment') is not None else []

    def run(self, evidence, job):
        sup = self.sup
        jd = self.scratch / 'jobs' / Path(job['job_dir']).name
        shutil.copytree(job['job_dir'], jd, symlinks=True)
        tree = self.trees / str(job['id'])
        tree.mkdir()
        try:
            snap = self.snap = evidence.snapshot(job, jd)
            snap['build_worktree' if job['kind'] == 'build' else 'review_worktree'] = str(tree)
            self.prints = 0
            if job['kind'] == 'build':
                self.build, self.build_tree = evidence.build_inputs(job, jd), tree.resolve()
                self.head = job['candidate_sha'] or job['base_sha']
                unchanged = evidence.response_only(job) or 'no changes since' in str(self.recorded('empty_patch'))
                self.status = '' if unchanged else ' M replay-recorded-build-changes\n'
                for name in ('check-baseline.json', 'precommit.json'):
                    (jd / name).unlink(missing_ok=True)
                sup.db.execute('DELETE FROM checks WHERE task_id=?', (job['task_id'],))
            else:
                self.head, self.status = evidence.review_tree(job, jd)
                self.build, self.build_tree = None, None
            outcome = sup.collect_outcome(dict(job, job_dir=str(jd), worktree=str(tree)), jd)
            columns = ', '.join('%s=?' % k for k in snap)
            values = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in snap.values()]
            sup.db.execute('UPDATE tasks SET %s WHERE id=?' % columns, values + [job['task_id']])
            sup.db.execute("UPDATE jobs SET state='completing', finished_at=NULL, counted=0, note=NULL, decision=NULL, "
                           'outcome=?, job_dir=?, worktree=? WHERE id=?',
                           (json.dumps(outcome), str(jd), str(tree), job['id']))
            row = sup.job_row(job['id'])
            sup.process_completion(dict(row), sup.task(job['task_id']), jd)
            return classify(job['kind'], dict(sup.job_row(job['id'])), sup.task(job['task_id']))
        except ReplayGap as exc:
            return {'verdict': 'unrecorded', 'state': None, 'detail': str(exc)}
        except (Exception, ReplayRefused) as exc:
            return {'verdict': 'replay_crash', 'state': None, 'detail': '%s: %s' % (type(exc).__name__, str(exc)[:300])}
        finally:
            try:
                sup.db.rollback()
            except sqlite3.Error:
                pass
            sup._tx_depth = 0
            shutil.rmtree(jd, ignore_errors=True)
            shutil.rmtree(tree, ignore_errors=True)

    def close(self):
        self.sup.close()


def classify(kind, job, task):
    state = task['state'] if task else None
    if kind == 'review':
        verdict = (loads(job.get('decision')) or {}).get('verdict') or job.get('state')
    elif str(job.get('note') or '').startswith('invalid_build'):
        verdict = 'invalid_build'
    elif state == 'review_pending':
        verdict = 'accepted'
    elif job.get('state') == 'finished':
        verdict = 'rejected'
    else:
        verdict = job.get('state')
    return {'verdict': verdict, 'state': state}


def replay_release(harness_dir, config_path, pristine, evidence, jobs, scratch):
    core = load_core(harness_dir)
    sandbox = Sandbox(core, config_path, pristine, scratch)
    try:
        return {job['id']: sandbox.run(evidence, job) for job in jobs}
    finally:
        sandbox.close()


def tally(jobs, decisions):
    counts = dict.fromkeys(('jobs', 'reviews', 'builds', 'blocked', 'crashes') + COUNTED_VERDICTS, 0)
    for job in jobs:
        decision = decisions[job['id']]
        counts['jobs'] += 1
        counts['reviews' if job['kind'] == 'review' else 'builds'] += 1
        if decision['verdict'] in COUNTED_VERDICTS:
            counts[decision['verdict']] += 1
        if decision['verdict'] == 'replay_crash':
            counts['crashes'] += 1
        if decision['state'] == 'blocked':
            counts['blocked'] += 1
    return counts


def rate(counts, key, denominator):
    return counts[key] / counts[denominator] if counts[denominator] else 0.0


def regressions(baseline, candidate):
    problems = []
    for key, denominator, label in (('invalid', 'reviews', 'invalid-review'), ('blocked', 'jobs', 'blocked-decision')):
        extra = candidate[key] - baseline[key]
        delta = rate(candidate, key, denominator) - rate(baseline, key, denominator)
        if extra > MAX_JOB_INCREASE or delta > MAX_RATE_INCREASE + 1e-9:
            problems.append('%s rate %.1f%% (%d/%d) vs current %.1f%% (%d/%d)' % (
                label, 100 * rate(candidate, key, denominator), candidate[key], candidate[denominator],
                100 * rate(baseline, key, denominator), baseline[key], baseline[denominator]))
    if candidate['crashes']:
        problems.append('%d candidate replay crashes' % candidate['crashes'])
    return problems


def replay_project(config_path, candidate_dir, baseline_dir, limit=None):
    raw = json.loads(Path(config_path).read_text())
    state_dir = Path(raw['state_dir']).expanduser()
    with tempfile.TemporaryDirectory(prefix='autopilot-decision-replay-') as tmp:
        root = Path(tmp)
        pristine = root / 'source.sqlite3'
        copy_database(state_dir, pristine)
        evidence = Evidence(pristine)
        try:
            jobs = evidence.replayable(limit)
            baseline = replay_release(baseline_dir, config_path, pristine, evidence, jobs, root / 'baseline')
            candidate = replay_release(candidate_dir, config_path, pristine, evidence, jobs, root / 'candidate')
        finally:
            evidence.close()
    changed = [{'job': j['id'], 'task': j['task_id'], 'kind': j['kind'],
                'current': baseline[j['id']], 'candidate': candidate[j['id']]}
               for j in jobs if baseline[j['id']] != candidate[j['id']]]
    recorded = [j for j in jobs if j['kind'] == 'review' and (loads(j['decision']) or {}).get('verdict')]
    agree = sum((loads(j['decision']) or {}).get('verdict') == baseline[j['id']]['verdict'] for j in recorded)
    base_counts, cand_counts = tally(jobs, baseline), tally(jobs, candidate)
    return {'project': raw.get('project'), 'config': str(config_path), 'current': base_counts, 'candidate': cand_counts,
            'changed': changed, 'recorded_review_decisions': len(recorded), 'current_matches_recorded': agree,
            'regressions': regressions(base_counts, cand_counts)}


def current_harness(home=None):
    path = Path(home or AUTOPILOT_HOME) / 'current' / 'harness'
    return path if (path / 'autopilot.py').is_file() else None


def render(report):
    lines = ['decision replay: candidate %s vs current %s' % (report['candidate'], report['current'])]
    for p in report['projects']:
        lines.append('%s: %d jobs (%d reviews, %d builds), %d changed decisions' % (
            p['project'], p['candidate']['jobs'], p['candidate']['reviews'], p['candidate']['builds'], len(p['changed'])))
        for label in ('current', 'candidate'):
            c = p[label]
            lines.append('  %-9s approve %d  revise %d  invalid %d  blocked %d  accepted %d  rejected %d  invalid_build %d  '
                         'unrecorded %d  crashes %d' % (label, c['approve'], c['revise'], c['invalid'], c['blocked'],
                                                        c['accepted'], c['rejected'], c['invalid_build'], c['unrecorded'],
                                                        c['crashes']))
        lines.append('  current release matches %d of %d recorded review decisions'
                     % (p['current_matches_recorded'], p['recorded_review_decisions']))
        for d in p['changed'][:50]:
            lines.append('  job %d %s %s: %s/%s -> %s/%s' % (d['job'], d['task'], d['kind'], d['current']['verdict'],
                                                           d['current']['state'], d['candidate']['verdict'],
                                                           d['candidate']['state']))
        for problem in p['regressions']:
            lines.append('  FAIL %s' % problem)
    lines.append('PASS' if report['passed'] else 'FAIL')
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='decision_replay.py',
                                 description='Replay supervisor review and build decisions of recorded jobs under two releases')
    ap.add_argument('--config', action='append', required=True)
    ap.add_argument('--harness', default=str(HARNESS), help='candidate harness directory (default: this one)')
    ap.add_argument('--baseline', help='current harness directory (default: $AUTOPILOT_HOME/current/harness)')
    ap.add_argument('--limit', type=int)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    sys.dont_write_bytecode = True
    baseline = Path(args.baseline) if args.baseline else current_harness()
    if not baseline or not (baseline / 'autopilot.py').is_file():
        print('decision_replay: no current release harness found; pass --baseline', file=sys.stderr)
        return 2
    projects = [replay_project(c, Path(args.harness), baseline, args.limit) for c in args.config]
    report = {'candidate': str(args.harness), 'current': str(baseline), 'projects': projects,
              'passed': not any(p['regressions'] for p in projects)}
    print(json.dumps(report, indent=1) if args.json else render(report))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
