from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import io
import tempfile
import time

ROOT = Path(os.environ.get('AUTOPILOT_HOME', Path.home() / 'Library/Application Support/Autopilot'))
CLEAN_PATH = '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'
PROJECT_CHECK_TIMEOUT = 5400


class ReleaseError(Exception):
    pass


def releases_dir(root=None):
    return Path(root or ROOT) / 'releases'


def ledger_path(root=None):
    return Path(root or ROOT) / 'releases.json'


def load_ledger(root=None):
    try:
        return json.loads(ledger_path(root).read_text())
    except (OSError, ValueError):
        return {'current': None, 'previous': None, 'gates': {}, 'history': []}


def save_ledger(data, root=None):
    path = ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def run(cmd, cwd=None, env=None, timeout=1800):
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return result.returncode, result.stdout, result.stderr


def clean_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE', 'ANTHROPIC', 'OPENAI', 'CODEX'))}
    env['PATH'] = CLEAN_PATH
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def build(repo, ref, root=None):
    rc, sha, err = run(['git', '-C', str(repo), 'rev-parse', '--verify', ref + '^{commit}'])
    if rc:
        raise ReleaseError('cannot resolve %s: %s' % (ref, err.strip()))
    sha = sha.strip()
    name = sha[:12]
    target = releases_dir(root) / name
    if target.exists():
        return name
    archive = subprocess.run(['git', '-C', str(repo), 'archive', '--format=tar', sha], capture_output=True)
    if archive.returncode:
        raise ReleaseError('git archive failed: %s' % archive.stderr.decode()[:500])
    tmp = target.with_name(name + '.partial')
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(tmp, filter='data')
    (tmp / 'RELEASE').write_text(json.dumps({'sha': sha, 'built_at': time.time(), 'repo': str(repo)}))
    os.replace(tmp, target)
    return name


def current_name(root=None):
    link = Path(root or ROOT) / 'current'
    return os.readlink(link).rstrip('/').split('/')[-1] if link.is_symlink() else None


def scratch_config(config, scratch):
    raw = json.loads(Path(config).read_text())
    raw['tasks_file'] = str((Path(config).parent / raw.get('tasks_file', 'tasks.json')).resolve())
    raw['state_dir'] = str(Path(scratch) / 'state')
    raw['mac_notifications'] = False
    path = Path(scratch) / 'config.json'
    path.write_text(json.dumps(raw))
    return path


def project_preflight(release_dir, config):
    with tempfile.TemporaryDirectory(prefix='autopilot-gate-') as scratch:
        copy = scratch_config(config, scratch)
        rc, out, err = run([sys.executable, str(Path(release_dir) / 'harness/autopilot.py'), '--config', str(copy), 'preflight', '--as-check'],
                           cwd=release_dir, env=clean_env(), timeout=PROJECT_CHECK_TIMEOUT)
    return rc, (out + err)[-1500:]


def project_gate(target, base_dir, config, preflight=project_preflight):
    rc, tail = preflight(target, config)
    result = {'candidate_rc': rc, 'tail': tail, 'base_rc': None}
    if rc:
        rc, retry_tail = preflight(target, config)
        result['candidate_retry_rc'] = rc
        if rc:
            result['tail'] = retry_tail
    if rc == 0:
        result['verdict'] = 'pass' if result['candidate_rc'] == 0 else 'pass-on-retry'
    elif base_dir is None:
        result['verdict'] = 'fail'
    else:
        base_rc, base_tail = preflight(base_dir, config)
        result['base_rc'] = base_rc
        result['verdict'] = 'main-already-failing' if base_rc else 'candidate-breaks-project'
        if base_rc:
            result['base_tail'] = base_tail
    return result


def gate(name, configs, accept_diffs=0, root=None, project_checks=True, preflight=project_preflight):
    target = releases_dir(root) / name
    if not (target / 'harness/autopilot.py').is_file():
        raise ReleaseError('release %s is not built' % name)
    py = sys.executable
    report = {'at': time.time(), 'tests': None, 'replay': {}, 'passed': False, 'accept_diffs': accept_diffs}
    rc, out, err = run([py, '-m', 'unittest', 'discover', '-s', 'tests'], cwd=target, env=clean_env())
    report['tests'] = {'rc': rc, 'tail': (out + err)[-1500:]}
    ok = rc == 0
    base = current_name(root)
    total_diffs = 0
    for config in configs:
        cmd = [py, str(target / 'harness/replay.py'), '--config', str(config), '--json']
        if base and base != name:
            cmd += ['--baseline', str(releases_dir(root) / base / 'harness')]
        rc, out, err = run(cmd, cwd=target, env=clean_env())
        try:
            data = json.loads(out)
        except ValueError:
            data = {'error': (out + err)[-1500:], 'differences': [], 'crashes': ['unparseable']}
        report['replay'][str(config)] = {'against': data.get('against'), 'jobs': data.get('jobs'),
                                         'differences': data.get('differences', [])[:50],
                                         'difference_count': len(data.get('differences', [])),
                                         'crashes': data.get('crashes', []), 'error': data.get('error')}
        if data.get('crashes') or data.get('error'):
            ok = False
        if base and base != name:
            total_diffs += len(data.get('differences', []))
    if total_diffs > accept_diffs:
        ok = False
    report['projects'] = {}
    if project_checks:
        base_dir = releases_dir(root) / base if base and base != name else None
        for config in configs:
            result = project_gate(target, base_dir, config, preflight)
            report['projects'][str(config)] = result
            if result['verdict'] in ('fail', 'candidate-breaks-project'):
                ok = False
    else:
        report['projects'] = {'skipped': 'project checks disabled for this gate'}
    report['difference_total'] = total_diffs
    report['baseline'] = base
    report['passed'] = ok
    ledger = load_ledger(root)
    ledger['gates'][name] = report
    save_ledger(ledger, root)
    return report


def service_labels(config):
    cfg = json.loads(Path(config).read_text())
    return cfg['service_label'], Path(cfg['state_dir']).expanduser()


def swap(name, root=None):
    base = Path(root or ROOT)
    link = base / 'current'
    tmp = base / 'current.tmp'
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(str(releases_dir(root) / name), tmp)
    os.replace(tmp, link)


def kickstart(label):
    return run(['launchctl', 'kickstart', '-k', 'gui/%d/%s' % (os.getuid(), label)])[0]


def canary_ok(state_dir, since):
    beat_path = Path(state_dir) / 'heartbeat.json'
    try:
        beat = json.loads(beat_path.read_text())
    except (OSError, ValueError):
        return False, 'no heartbeat'
    if float(beat.get('at', 0)) <= since:
        return False, 'heartbeat not refreshed since promotion'
    try:
        os.kill(int(beat['pid']), 0)
    except (OSError, KeyError, ValueError):
        return False, 'supervisor pid not alive'
    db = sqlite3.connect('file:%s?mode=ro' % (Path(state_dir) / 'autopilot.sqlite3'), uri=True)
    errors = db.execute("SELECT count(*) FROM events WHERE at>? AND message LIKE 'tick error%'", (since,)).fetchone()[0]
    db.close()
    if errors:
        return False, '%d tick errors since promotion' % errors
    return True, 'ok'


def watch(configs, since, seconds, poll=15, clock=time.time, sleep=time.sleep):
    deadline = since + seconds
    last = {}
    while True:
        healthy = True
        for config in configs:
            _, state = service_labels(config)
            ok, why = canary_ok(state, since)
            last[str(config)] = why
            if not ok:
                healthy = False
                if 'tick errors' in why or (clock() > since + 180 and why != 'ok'):
                    return False, last
        if clock() >= deadline:
            return healthy, last
        sleep(poll)


def promote(name, configs, canary_seconds=600, root=None, force_gate=False):
    ledger = load_ledger(root)
    report = ledger['gates'].get(name)
    if not force_gate and not (report and report.get('passed')):
        raise ReleaseError('release %s has no passing gate; run gate first' % name)
    previous = current_name(root)
    if previous == name:
        return True, {'note': 'already current'}
    since = time.time()
    swap(name, root)
    for config in configs:
        kickstart(service_labels(config)[0])
    ok, detail = watch(configs, since, canary_seconds)
    ledger = load_ledger(root)
    entry = {'at': since, 'release': name, 'from': previous, 'canary': detail, 'result': 'promoted' if ok else 'rolled_back'}
    if ok:
        ledger['previous'], ledger['current'] = previous, name
    elif previous:
        swap(previous, root)
        for config in configs:
            kickstart(service_labels(config)[0])
    ledger['history'].append(entry)
    save_ledger(ledger, root)
    return ok, detail


def rollback(configs, root=None):
    ledger = load_ledger(root)
    target = ledger.get('previous')
    if not target:
        raise ReleaseError('no previous release recorded')
    current = current_name(root)
    swap(target, root)
    for config in configs:
        kickstart(service_labels(config)[0])
    ledger['previous'], ledger['current'] = current, target
    ledger['history'].append({'at': time.time(), 'release': target, 'from': current, 'result': 'manual_rollback'})
    save_ledger(ledger, root)
    return target


def in_use():
    rc, out, _ = run(['ps', '-axo', 'command='])
    return out


def prune(keep=5, root=None):
    ledger = load_ledger(root)
    protected = {ledger.get('current'), ledger.get('previous'), current_name(root)}
    entries = sorted((p for p in releases_dir(root).iterdir() if p.is_dir() and not p.name.endswith('.partial')),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    running = in_use()
    removed = []
    for path in entries[keep:]:
        if path.name in protected or str(path) in running:
            continue
        shutil.rmtree(path)
        removed.append(path.name)
    return removed


def main(argv=None):
    ap = argparse.ArgumentParser(prog='release.py', description='Build, gate, promote and roll back pinned harness releases')
    sub = ap.add_subparsers(dest='command', required=True)
    b = sub.add_parser('build')
    b.add_argument('--repo', required=True)
    b.add_argument('--ref', default='origin/main')
    for name in ('gate', 'promote'):
        p = sub.add_parser(name)
        p.add_argument('release')
        p.add_argument('--config', action='append', required=True)
        if name == 'gate':
            p.add_argument('--accept-diffs', type=int, default=0)
            p.add_argument('--skip-project-checks', action='store_true')
        else:
            p.add_argument('--canary-seconds', type=int, default=600)
    r = sub.add_parser('rollback')
    r.add_argument('--config', action='append', required=True)
    pr = sub.add_parser('prune')
    pr.add_argument('--keep', type=int, default=5)
    sub.add_parser('status')
    args = ap.parse_args(argv)
    try:
        if args.command == 'build':
            print(build(args.repo, args.ref))
        elif args.command == 'gate':
            report = gate(args.release, args.config, args.accept_diffs, project_checks=not args.skip_project_checks)
            print(json.dumps(report, indent=1))
            return 0 if report['passed'] else 1
        elif args.command == 'promote':
            ok, detail = promote(args.release, args.config, args.canary_seconds)
            print(('promoted %s' if ok else 'canary failed; rolled back from %s') % args.release, json.dumps(detail))
            return 0 if ok else 1
        elif args.command == 'rollback':
            print('rolled back to %s' % rollback(args.config))
        elif args.command == 'prune':
            print('removed: %s' % (', '.join(prune(args.keep)) or 'none'))
        elif args.command == 'status':
            ledger = load_ledger()
            print('current: %s  previous: %s' % (current_name(), ledger.get('previous')))
            for name, g in sorted(ledger['gates'].items(), key=lambda kv: kv[1]['at']):
                verdicts = ','.join(v.get('verdict', '?') for v in (g.get('projects') or {}).values() if isinstance(v, dict)) or 'none'
                print('  %s gate %s (diffs %s, tests rc %s, projects %s)' % (name, 'pass' if g['passed'] else 'FAIL',
                                                                             g.get('difference_total'), g['tests']['rc'], verdicts))
            for h in ledger['history'][-10:]:
                print('  %s %s -> %s %s' % (time.strftime('%Y-%m-%d %H:%M', time.localtime(h['at'])),
                                            h.get('from'), h['release'], h['result']))
    except ReleaseError as exc:
        print('release: %s' % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
