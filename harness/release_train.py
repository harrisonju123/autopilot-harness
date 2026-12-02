from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import subprocess
import sys
import re
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import heartbeat
import release
import capacity

LABEL = 'com.autopilot.release-train'
DIGEST_HEADING = '## Release train'
DIGEST_MAX_ENTRIES = 60
NOTIFY_LIMIT = 200
WINDOW_RE = re.compile(r'^Window: (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) to ', re.M)
DEFAULTS = {'enabled': False, 'repo': str(Path.home() / 'autopilot'), 'remote': 'origin', 'branch': 'main',
            'configs': [], 'canary_seconds': 600, 'min_promotion_interval_seconds': 3600,
            'interval_seconds': 900, 'gate_error_retries': 3, 'gate_error_backoff_seconds': 300}


def home(root=None):
    return Path(root or os.environ.get('AUTOPILOT_HOME') or release.ROOT)


def config_path(root=None):
    return home(root) / 'release-train.json'


def state_path(root):
    return home(root) / 'release-train-state.json'


def log_path(root):
    return home(root) / 'release-train.log'


def reports_dir(root):
    return home(root) / 'release-train-reports'


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def load_config(path):
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw.get('enabled'), bool):
        raise ValueError('%s: enabled must be true or false' % path)
    if not isinstance(raw.get('configs'), list) or not raw['configs'] or not all(isinstance(c, str) for c in raw['configs']):
        raise ValueError('%s: configs must list project config paths' % path)
    cfg = dict(DEFAULTS, **raw)
    for key in ('canary_seconds', 'min_promotion_interval_seconds', 'interval_seconds'):
        value = cfg[key]
        floor_ok = value >= 0 if key == 'min_promotion_interval_seconds' else value > 0
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not floor_ok:
            raise ValueError('%s: %s must be a %s number' % (path, key, 'nonnegative' if key == 'min_promotion_interval_seconds' else 'positive'))
    retries = cfg['gate_error_retries']
    if type(retries) is not int or retries < 0:
        raise ValueError('gate_error_retries must be a nonnegative integer')
    backoff = cfg['gate_error_backoff_seconds']
    if type(backoff) not in (int, float) or not 0 < backoff < float('inf'):
        raise ValueError('gate_error_backoff_seconds must be a finite positive number')
    cfg['configs'] = [str(Path(c).expanduser()) for c in cfg['configs']]
    cfg['repo'] = str(Path(cfg['repo']).expanduser())
    return cfg


def log(root, action, **detail):
    entry = dict(at=time.time(), action=action, **detail)
    path = log_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(entry) + '\n')
    return entry


def read_log(root, since=0):
    try:
        lines = log_path(root).read_text().splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get('at', 0) >= since:
            entries.append(entry)
    return entries


def git_head(cfg):
    rc, _, err = release.run(['git', '-C', cfg['repo'], 'fetch', '--quiet', cfg['remote'], cfg['branch']],
                             env=release.clean_env(), timeout=300)
    if rc:
        raise release.ReleaseError('fetch failed: %s' % err.strip()[:300])
    rc, out, err = release.run(['git', '-C', cfg['repo'], 'rev-parse', '--verify',
                                '%s/%s^{commit}' % (cfg['remote'], cfg['branch'])], env=release.clean_env())
    if rc:
        raise release.ReleaseError('cannot resolve %s/%s: %s' % (cfg['remote'], cfg['branch'], err.strip()[:300]))
    return out.strip()


def git_is_ancestor(cfg, older, newer):
    rc, _, _ = release.run(['git', '-C', cfg['repo'], 'merge-base', '--is-ancestor', older, newer], env=release.clean_env())
    return rc == 0


def other_promotions():
    rc, out, _ = release.run(['ps', '-axo', 'pid=,command='])
    if rc:
        return ['process list unavailable']
    found = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0] != str(os.getpid()) and 'release.py' in parts[1] \
                and ' promote ' in ' %s ' % parts[1]:
            found.append(parts[1][:200])
    return found


def pid_alive(pid):
    return heartbeat.pid_alive(pid)


def release_sha(name, root):
    return read_json(release.releases_dir(root) / name / 'RELEASE', {}).get('sha') if name else None


def last_promotion_at(state, ledger):
    times = [h.get('at') or 0 for h in ledger.get('history', [])]
    return max(times + [state.get('last_promotion_at') or 0])


def replay_counts(report):
    replay = report.get('replay') or {}
    listed = sum(max(r.get('difference_count') or 0, len(r.get('differences') or [])) for r in replay.values())
    diffs = max(listed, report.get('difference_total') or 0)
    crashes = sum(len(r.get('crashes') or []) for r in replay.values())
    errors = sum(1 for r in replay.values() if r.get('error'))
    return diffs, crashes, errors


def run_gate(name, configs, accept_diffs=0, root=None, marker_fd=None):
    command = ['nice', '-n', '10', sys.executable, str(Path(release.__file__).resolve()),
               'gate', name, '--accept-diffs', str(accept_diffs)]
    for config in configs:
        command += ['--config', str(config)]
    env = release.clean_env()
    env['AUTOPILOT_HOME'] = str(home(root))
    result = subprocess.run(command, env=env, capture_output=True, text=True,
                            pass_fds=(marker_fd,) if marker_fd is not None else ())
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise release.ReleaseError('gate command rc %s: %s' % (
            result.returncode, (result.stdout + result.stderr)[-2000:])) from exc
    if (not isinstance(report, dict) or type(report.get('passed')) is not bool
            or result.returncode != (0 if report['passed'] else 1)):
        raise release.ReleaseError('gate command returned invalid result (rc %s)' % result.returncode)
    return report


def notification(name, reason, report):
    head = 'HEALTH: release train held %s' % (name or '?')
    tail = '; report %s' % (report or 'none')
    room = NOTIFY_LIMIT - len(head) - len(tail) - 3
    if room >= 8:
        return '%s (%s)%s' % (head, reason if len(reason) <= room else reason[:room - 1] + '~', tail)
    if len(head) + len(tail) <= NOTIFY_LIMIT:
        return head + tail
    return ('HEALTH: train held; report %s' % (report or 'none'))[-NOTIFY_LIMIT:]


class Train:
    def __init__(self, cfg, root=None, rel=release, head=None, is_ancestor=None, promotions=None,
                 notify=heartbeat.notify, clock=time.time, pid=None, gate=run_gate):
        self.cfg = cfg
        self.root = home(root)
        self.rel = rel
        self.gate = gate
        self.head = head or (lambda: git_head(cfg))
        self.is_ancestor = is_ancestor or (lambda older, newer: git_is_ancestor(cfg, older, newer))
        self.promotions = promotions or other_promotions
        self.notify_fn = notify
        self.clock = clock
        self.pid = pid or os.getpid()

    def state(self):
        return read_json(state_path(self.root), {})

    def save(self, state):
        write_json(state_path(self.root), state)

    def wait(self, state, reason, **detail):
        if state.get('waiting') != reason:
            state['waiting'] = reason
            self.save(state)
            log(self.root, 'waiting', reason=reason, **detail)
        return 'waiting: ' + reason

    def hold(self, state, sha, name, short, reason, report=None):
        state['hold'] = {'sha': sha, 'release': name, 'reason': reason, 'report': report, 'at': self.clock()}
        state.pop('waiting', None)
        self.save(state)
        log(self.root, 'held', sha=sha, release=name, reason=reason, report=report)
        self.notify_fn(notification(name or (sha or '')[:12], short, report), 'Autopilot release train')
        return 'held: ' + reason

    def write_report(self, name, report):
        path = reports_dir(self.root) / ('%s-%d-%d.json' % (name, int(self.clock()), time.time_ns()))
        write_json(path, report)
        return str(path)

    def error_report(self, stage, sha, name, exc):
        tb = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        return self.write_report(name or (sha or 'unknown')[:12], {
            'at': self.clock(), 'stage': stage, 'sha': sha, 'release': name, 'passed': False,
            'error': '%s: %s' % (type(exc).__name__, str(exc)[:2000]), 'traceback': tb[-4000:]})

    def retry_gate_error(self, state, sha, name, reason, report):
        previous = state.get('gate_retry') or {}
        errors = previous.get('errors', 0) + 1 if previous.get('sha') == sha else 1
        if errors > self.cfg.get('gate_error_retries', 3):
            state.pop('gate_retry', None)
            return self.hold(state, sha, name, 'gate error',
                             'gate error after %d retries: %s' % (errors - 1, reason), report)
        retry_at = self.clock() + self.cfg.get('gate_error_backoff_seconds', 300)
        state['gate_retry'] = {'sha': sha, 'release': name, 'errors': errors,
                               'retry_at': retry_at, 'report': report}
        self.save(state)
        log(self.root, 'gate retry', sha=sha, release=name, errors=errors, retry_at=retry_at, report=report)
        return self.wait(state, 'gate error backoff', sha=sha, retry_at=retry_at)

    def services(self):
        return [self.rel.service_labels(config)[0] for config in self.cfg['configs']]

    def restore(self, previous):
        detail = {'target': previous, 'current': self.rel.current_name(self.root)}
        if detail['current'] == previous:
            detail['restored'] = True
            return detail
        if not previous:
            detail.update(restored=False, error='no previous release to restore')
            return detail
        try:
            self.rel.swap(previous, self.root)
            detail['kickstart'] = {label: self.rel.kickstart(label) for label in self.services()}
        except Exception as exc:
            detail['error'] = '%s: %s' % (type(exc).__name__, str(exc)[:300])
        detail['current'] = self.rel.current_name(self.root)
        detail['restored'] = detail['current'] == previous
        return detail

    def after_failed_canary(self, state, sha, name, previous, detail, report, what='canary failed'):
        current = self.rel.current_name(self.root)
        if current not in (name, previous):
            state.pop('canary', None)
            path = self.write_report(name or (sha or 'unknown')[:12], {
                'at': self.clock(), 'stage': 'reconcile', 'sha': sha, 'release': name, 'previous': previous,
                'current': current, 'canary': detail, 'canary_report': report, 'passed': False})
            log(self.root, 'preserved', sha=sha, release=name, previous=previous, current=current, canary=detail)
            return self.hold(state, sha, name, 'reconciliation needed',
                             '%s but current is %s, neither %s nor %s; current preserved, reconcile manually'
                             % (what, current or 'nothing', name, previous or 'nothing'), path)
        restored = self.restore(previous)
        log(self.root, 'restore', sha=sha, release=name, previous=previous, restore=restored)
        if not restored['restored']:
            state['recovery'] = {'sha': sha, 'release': name, 'previous': previous, 'at': self.clock(),
                                 'canary': detail, 'restore': restored}
            state.pop('canary', None)
            return self.hold(state, sha, name, 'rollback unconfirmed',
                             '%s and current could not be restored to %s (current %s); train stopped'
                             % (what, previous or 'nothing', restored.get('current')), report)
        state.pop('canary', None)
        log(self.root, 'rolled back', sha=sha, release=name, previous=previous, canary=detail)
        failed = [label for label, rc in (restored.get('kickstart') or {}).items() if rc]
        notes = (['kickstart failed for %s' % ', '.join(failed)] if failed else []) + \
            ([restored['error']] if restored.get('error') else [])
        return self.hold(state, sha, name, 'canary rolled back', '%s; current restored to %s%s' % (
            what, previous or 'nothing', ''.join('; ' + n for n in notes)), report)

    def recover_interrupted(self, state, canary):
        sha, name, previous = canary.get('sha'), canary.get('release'), canary.get('previous')
        since = canary.get('at') or 0
        entries = [h for h in self.rel.load_ledger(self.root).get('history', [])
                   if h.get('release') == name and (h.get('at') or 0) >= since - 5]
        result = entries[-1].get('result') if entries else None
        if result == 'promoted' and self.rel.current_name(self.root) == name:
            state.pop('canary')
            self.save(state)
            log(self.root, 'promoted', sha=sha, release=name, previous=previous, canary=entries[-1].get('canary'))
            return 'promoted %s' % name
        detail = {'interrupted': True, 'ledger_result': result}
        return self.after_failed_canary(state, sha, name, previous, detail, canary.get('report'),
                                        'previous canary was interrupted')

    def promotion_blocked(self, state):
        ledger = self.rel.load_ledger(self.root)
        since = self.clock() - last_promotion_at(state, ledger)
        if since < self.cfg['min_promotion_interval_seconds']:
            return 'promotion interval limit'
        if self.promotions():
            return 'canary running'
        return None

    def run(self):
        state = self.state()
        recovery = state.get('recovery')
        if recovery:
            if self.rel.current_name(self.root) != recovery.get('previous'):
                return 'held: recovery needed'
            state.pop('recovery')
            self.save(state)
            log(self.root, 'recovery cleared', sha=recovery.get('sha'), release=recovery.get('release'),
                previous=recovery.get('previous'))
        canary = state.get('canary')
        if canary:
            fresh = self.clock() - (canary.get('at') or 0) < self.cfg['canary_seconds'] + 3600
            if fresh and canary.get('pid') != self.pid and pid_alive(canary.get('pid')):
                return self.wait(state, 'canary running', release=canary.get('release'))
            return self.recover_interrupted(state, canary)
        retry = state.get('gate_retry')
        if retry:
            sha = retry['sha']
            if self.clock() < retry['retry_at']:
                return self.wait(state, 'gate error backoff', sha=sha, retry_at=retry['retry_at'])
        else:
            try:
                sha = self.head()
            except release.ReleaseError as exc:
                return self.wait(state, str(exc))
        hold = state.get('hold')
        if hold and hold.get('sha') == sha:
            return 'held'
        current = self.rel.current_name(self.root)
        if current and sha[:12] == current:
            state.pop('gate_retry', None)
            self.save(state)
            if state.pop('waiting', None) is not None:
                self.save(state)
            return 'current'
        if hold:
            state.pop('hold')
            self.save(state)
            log(self.root, 'hold cleared', sha=sha, previous=hold)
        current_sha = release_sha(current, self.root)
        if current_sha and self.is_ancestor(sha, current_sha):
            state.pop('gate_retry', None)
            self.save(state)
            return self.wait(state, 'main %s is not newer than current %s' % (sha[:12], current))
        blocked = self.promotion_blocked(state)
        if blocked:
            return self.wait(state, blocked, sha=sha)
        try:
            name = retry['release'] if retry else self.rel.build(self.cfg['repo'], sha, self.root)
        except Exception as exc:
            path = self.error_report('build', sha, None, exc)
            return self.hold(state, sha, None, 'build failed', 'build failed: %s' % str(exc)[:300], path)
        if not retry:
            log(self.root, 'built', sha=sha, release=name)
        try:
            with capacity.Capacity(self.root).gate_in_progress(self.pid) as marker:
                report = self.gate(name, self.cfg['configs'], 0, self.root, marker_fd=marker.fileno())
            diffs, crashes, errors = replay_counts(report)
            tests_rc = (report.get('tests') or {}).get('rc')
        except Exception as exc:
            path = self.error_report('gate', sha, name, exc)
            log(self.root, 'gate', sha=sha, release=name, passed=False, error=str(exc)[:300], report=path)
            return self.retry_gate_error(state, sha, name, str(exc)[:300], path)
        path = self.write_report(name, report)
        passed = report.get('passed') is True and tests_rc == 0 and not (diffs or crashes or errors)
        log(self.root, 'gate', sha=sha, release=name, passed=passed, differences=diffs, crashes=crashes,
            replay_errors=errors, tests_rc=tests_rc, baseline=report.get('baseline'), report=path)
        if not passed and tests_rc != 1 and not diffs and (errors or tests_rc != 0 or not crashes):
            return self.retry_gate_error(state, sha, name, 'tests rc %s, %d replay errors' % (tests_rc, errors), path)
        state.pop('gate_retry', None)
        self.save(state)
        if not passed:
            return self.hold(state, sha, name, 'gate failed', 'gate failed (tests rc %s, %d replay differences, '
                             '%d crashes, %d replay errors)' % (tests_rc, diffs, crashes, errors), path)
        state = self.state()
        blocked = self.promotion_blocked(state)
        if blocked:
            return self.wait(state, blocked, sha=sha)
        state.pop('waiting', None)
        state['canary'] = {'pid': self.pid, 'sha': sha, 'release': name, 'previous': current,
                           'at': self.clock(), 'report': path}
        state['last_promotion_at'] = self.clock()
        self.save(state)
        log(self.root, 'canary started', sha=sha, release=name, previous=current)
        try:
            ok, detail = self.rel.promote(name, self.cfg['configs'], self.cfg['canary_seconds'], self.root)
        except Exception as exc:
            ok, detail = False, {'error': '%s: %s' % (type(exc).__name__, str(exc)[:300])}
            return self.after_failed_canary(state, sha, name, current, detail, path, 'promote raised %s' % detail['error'])
        if ok:
            state.pop('canary', None)
            self.save(state)
            log(self.root, 'promoted', sha=sha, release=name, previous=current, canary=detail)
            return 'promoted %s' % name
        return self.after_failed_canary(state, sha, name, current, detail, path)


def entry_line(e):
    when = time.strftime('%Y-%m-%d %H:%M', time.localtime(e.get('at') or 0))
    name = e.get('release') or (e.get('sha') or '')[:12] or '-'
    action = e.get('action')
    if action == 'gate':
        if e.get('error'):
            text = 'gate ERROR %s: %s; %s' % (name, e['error'], e.get('report'))
        else:
            text = 'gate %s %s: %s differences, %s crashes, tests rc %s; %s' % (
                'passed' if e.get('passed') else 'FAILED', name, e.get('differences', 0), e.get('crashes', 0),
                e.get('tests_rc'), e.get('report'))
    elif action in ('promoted', 'rolled back', 'canary started'):
        text = '%s %s (from %s)' % (action, name, e.get('previous') or 'nothing')
    elif action == 'held':
        text = 'held %s: %s; report %s' % (name, e.get('reason'), e.get('report') or 'none')
    elif action == 'hold cleared':
        text = 'hold cleared; main moved to %s' % name
    elif action == 'built':
        text = 'built %s' % name
    elif action == 'gate retry':
        text = 'gate retry %s after error %s; retry at %s; %s' % (
            name, e.get('errors'), e.get('retry_at'), e.get('report'))
    elif action == 'waiting':
        text = 'waiting: %s' % e.get('reason')
    elif action == 'restore':
        r = e.get('restore') or {}
        text = 'restore to %s %s' % (e.get('previous') or 'nothing', 'confirmed' if r.get('restored') else
                                     'NOT confirmed (current %s)' % r.get('current'))
    elif action == 'preserved':
        text = 'kept current %s after canary of %s (previous %s); reconcile manually' % (
            e.get('current') or 'nothing', name, e.get('previous') or 'nothing')
    elif action == 'recovery cleared':
        text = 'recovery cleared; current is %s again' % (e.get('previous') or 'nothing')
    else:
        text = '%s %s' % (action, name)
    return '- %s %s' % (when, text)


def digest_lines(root, since, state, enabled=True, config=None):
    lines = [DIGEST_HEADING]
    if not enabled:
        lines.append('- Train disabled in %s' % config)
    recovery = state.get('recovery')
    if recovery:
        lines.append('- RECOVERY NEEDED: current is not %s after a failed canary of %s' % (
            recovery.get('previous') or 'nothing', recovery.get('release')))
    hold = state.get('hold')
    if hold:
        lines.append('- Train held at %s: %s; report %s' % (hold.get('release') or (hold.get('sha') or '')[:12],
                                                          hold.get('reason'), hold.get('report') or 'none'))
    if state.get('waiting'):
        lines.append('- Waiting: %s' % state['waiting'])
    entries = [entry_line(e) for e in read_log(root, since)]
    if len(entries) > DIGEST_MAX_ENTRIES:
        lines.append('- ... %d earlier actions in %s' % (len(entries) - DIGEST_MAX_ENTRIES, log_path(root)))
        entries = entries[-DIGEST_MAX_ENTRIES:]
    lines += entries
    if len(lines) == 1:
        lines.append('- no train activity')
    return lines


def digest_since(text, fallback):
    m = WINDOW_RE.search(text)
    if not m:
        return fallback
    try:
        return time.mktime(time.strptime(m.group(1), '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return fallback


def replace_section(text, section):
    marker = '\n%s\n' % DIGEST_HEADING
    start = text.find(marker)
    if start < 0:
        return text.rstrip('\n') + '\n\n' + section
    nxt = text.find('\n## ', start + len(marker) - 1)
    rest = text[nxt + 1:] if nxt >= 0 else ''
    return text[:start].rstrip('\n') + '\n\n' + section + ('\n' + rest if rest else '')


def annotate_digests(cfg, root, today=None, now=None):
    today = today or time.strftime('%Y-%m-%d')
    now = time.time() if now is None else now
    state = read_json(state_path(root), {})
    annotated = []
    for config in cfg['configs']:
        project = read_json(config, {})
        if not project.get('state_dir'):
            continue
        path = Path(project['state_dir']).expanduser() / 'digests' / ('digest-%s.md' % today)
        try:
            text = path.read_text()
            before = path.stat()
        except OSError:
            continue
        lines = digest_lines(root, digest_since(text, now - 86400), state, cfg['enabled'], config_path(root))
        updated = replace_section(text, '\n'.join(lines) + '\n')
        if updated == text:
            continue
        tmp = path.with_name(path.name + '.train.tmp')
        tmp.write_text(updated)
        try:
            after = path.stat()
        except OSError:
            tmp.unlink()
            continue
        if (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size):
            tmp.unlink()
            continue
        os.replace(tmp, path)
        annotated.append(str(path))
    return annotated


def run_once(path=None, root=None, **train_args):
    root = home(root)
    cfg = load_config(path or config_path(root))
    root.mkdir(parents=True, exist_ok=True)
    with open(root / 'release-train.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 'another train run is active'
        result = Train(cfg, root, **train_args).run() if cfg['enabled'] else 'disabled'
        annotate_digests(cfg, root)
        return result


def install(path=None, root=None):
    root = home(root)
    path = Path(path or config_path(root)).resolve()
    cfg = load_config(path)
    plist = {
        'Label': LABEL,
        'ProgramArguments': [sys.executable, str(Path(__file__).absolute()), '--config', str(path), 'run'],
        'EnvironmentVariables': {'AUTOPILOT_HOME': str(root), 'PATH': release.CLEAN_PATH},
        'StartInterval': int(cfg['interval_seconds']),
        'RunAtLoad': True,
        'ProcessType': 'Standard',
        'StandardOutPath': str(root / 'release-train.stdout.log'),
        'StandardErrorPath': str(root / 'release-train.stderr.log'),
    }
    target = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
    data = plistlib.dumps(plist)
    domain = 'gui/%d' % os.getuid()
    if target.exists() and target.read_bytes() != data:
        subprocess.run(['launchctl', 'bootout', '%s/%s' % (domain, LABEL)], capture_output=True)
    target.write_bytes(data)
    loaded = subprocess.run(['launchctl', 'print', '%s/%s' % (domain, LABEL)], capture_output=True).returncode == 0
    if not loaded:
        subprocess.run(['launchctl', 'bootstrap', domain, str(target)], check=True)
    return target


def print_status(path=None, root=None):
    root = home(root)
    cfg = load_config(path or config_path(root))
    state = read_json(state_path(root), {})
    print('enabled: %s  current: %s  repo: %s/%s' % (cfg['enabled'], release.current_name(root), cfg['remote'], cfg['branch']))
    for key in ('recovery', 'hold', 'canary', 'gate_retry', 'waiting'):
        if state.get(key):
            print('%s: %s' % (key, json.dumps(state[key])))
    for e in read_log(root)[-15:]:
        print('%s %s' % (time.strftime('%Y-%m-%d %H:%M', time.localtime(e['at'])),
                         json.dumps({k: v for k, v in e.items() if k not in ('at', 'canary')})))


def main(argv=None):
    ap = argparse.ArgumentParser(prog='release_train.py', description='Build, gate and promote new harness main commits')
    ap.add_argument('--config')
    ap.add_argument('command', choices=['run', 'install', 'status'])
    args = ap.parse_args(argv)
    try:
        if args.command == 'install':
            print('installed %s' % install(args.config))
        elif args.command == 'status':
            print_status(args.config)
        else:
            print('%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), run_once(args.config)))
    except (OSError, ValueError) as exc:
        print('release_train: %s' % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
