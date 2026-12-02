from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

HARNESS = Path(__file__).absolute().parent


def load_core(harness_dir):
    path = Path(harness_dir) / 'autopilot.py'
    spec = importlib.util.spec_from_file_location('autopilot_replay_%d' % abs(hash(str(path))), path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


def summarize(outcome):
    result = outcome.get('result') if isinstance(outcome.get('result'), dict) else {}
    return {
        'kind': outcome.get('kind'),
        'status': result.get('status'),
        'verdict': result.get('verdict'),
        'reviewed_sha': result.get('reviewed_sha'),
        'findings': len(result.get('findings') or []),
    }


def finished_jobs(state_dir, limit=None):
    db = sqlite3.connect('file:%s?mode=ro' % (Path(state_dir) / 'autopilot.sqlite3'), uri=True)
    db.row_factory = sqlite3.Row
    query = 'SELECT * FROM jobs WHERE finished_at IS NOT NULL ORDER BY id'
    rows = [dict(r) for r in db.execute(query).fetchall()]
    db.close()
    rows = [r for r in rows if r['job_dir'] and Path(r['job_dir']).is_dir()]
    return rows[-limit:] if limit else rows


def replay(config_path, harness_dir=HARNESS, limit=None):
    core = load_core(harness_dir)
    sup = core.Supervisor(config_path)
    out = {}
    for job in finished_jobs(sup.cfg.state_dir, limit):
        try:
            outcome = sup.collect_outcome(job, Path(job['job_dir']))
            out[str(job['id'])] = summarize(outcome)
        except Exception as exc:
            out[str(job['id'])] = {'kind': 'replay_crash', 'error': '%s: %s' % (type(exc).__name__, str(exc)[:300])}
    return out


def recorded(config_path, harness_dir=HARNESS, limit=None):
    core = load_core(harness_dir)
    cfg = core.Config(config_path)
    out = {}
    for job in finished_jobs(cfg.state_dir, limit):
        try:
            out[str(job['id'])] = summarize(json.loads(job['outcome'] or '{}'))
        except ValueError:
            out[str(job['id'])] = {'kind': None}
    return out


def compare(baseline, candidate):
    diffs = []
    for jid in sorted(set(baseline) | set(candidate), key=int):
        if baseline.get(jid) != candidate.get(jid):
            diffs.append({'job': int(jid), 'baseline': baseline.get(jid), 'candidate': candidate.get(jid)})
    return diffs


def main(argv=None):
    ap = argparse.ArgumentParser(prog='replay.py', description='Re-run recorded job outcomes through a harness version')
    ap.add_argument('--config', required=True)
    ap.add_argument('--harness', default=str(HARNESS), help='harness directory to evaluate (default: this one)')
    ap.add_argument('--baseline', help='harness directory to compare against; omit to compare with recorded outcomes')
    ap.add_argument('--limit', type=int)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    candidate = replay(args.config, args.harness, args.limit)
    baseline = replay(args.config, args.baseline, args.limit) if args.baseline else recorded(args.config, args.harness, args.limit)
    diffs = compare(baseline, candidate)
    crashes = [j for j, v in candidate.items() if v.get('kind') == 'replay_crash']
    report = {'jobs': len(candidate), 'differences': diffs, 'crashes': crashes,
              'against': 'harness ' + args.baseline if args.baseline else 'recorded outcomes'}
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print('replayed %d jobs against %s: %d differences, %d crashes'
              % (len(candidate), report['against'], len(diffs), len(crashes)))
        for d in diffs[:50]:
            print('  job %(job)s: %(baseline)s -> %(candidate)s' % d)
    return 1 if (crashes or (args.baseline and diffs)) else 0


if __name__ == '__main__':
    raise SystemExit(main())
