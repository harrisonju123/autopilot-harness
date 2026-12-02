from __future__ import annotations

import argparse
import fcntl
import hashlib
import html
import http.server
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import shlex
import sqlite3
import statistics
import subprocess
import sys
import threading
import time

HARNESS = Path(__file__).absolute().parent
sys.path.insert(0, str(HARNESS))
import autopilot as core
import eta

TICK_SECONDS = 120
ANSWER_SOURCES = ('deterministic', 'answer_job', 'recommendation', 'operator')
STYLE = """
body{font:14px -apple-system,BlinkMacSystemFont,Helvetica,Arial,sans-serif;margin:24px;color:#1d1d1f;background:#f5f5f7}
h1{font-size:20px;margin:0 0 4px}h2{font-size:17px;margin:0 0 12px}h3{font-size:14px;margin:18px 0 6px;color:#444}
section{background:#fff;border-radius:10px;padding:16px 20px;margin:16px 0;box-shadow:0 1px 3px rgba(0,0,0,.08)}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #eee;vertical-align:top}
th{font-weight:600;color:#555}.muted{color:#777}.ok{color:#1a7f37}.bad{color:#c62828;font-weight:600}.warn{color:#9a6700}
.tiles{display:flex;flex-wrap:wrap;gap:8px}.tile{border:1px solid #e5e5e5;border-radius:8px;padding:6px 12px;min-width:80px}
.tile b{display:block;font-size:18px}pre{white-space:pre-wrap;word-break:break-word;margin:0;font:12px ui-monospace,Menlo,monospace}
"""


def esc(value):
    return html.escape('' if value is None else str(value), quote=True)


def safe_text(value):
    return esc(core.redact(value))


def duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return '%dm' % (seconds // 60)
    if seconds < 86400:
        return '%dh %02dm' % (seconds // 3600, seconds % 3600 // 60)
    return '%dd %02dh' % (seconds // 86400, seconds % 86400 // 3600)


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def read_lock_pid(state_dir):
    try:
        return (Path(state_dir) / 'supervisor.lock').read_text(errors='replace').strip() or None
    except OSError:
        return None


def local_midnight(t):
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def open_readonly(state_dir):
    path = Path(state_dir) / 'autopilot.sqlite3'
    if not path.is_file():
        raise FileNotFoundError('no state database at %s' % path)
    db = sqlite3.connect('file:%s?mode=ro' % path.as_posix().replace('?', '%3f').replace('#', '%23'), uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def project_snapshot(config_path, t=None):
    t = time.time() if t is None else t
    config_path = Path(config_path).expanduser()
    cfg = json.loads(config_path.read_text())
    state_dir = Path(cfg['state_dir']).expanduser()
    snap = {'name': str(cfg.get('display_name') or cfg.get('project') or config_path.parent.name),
            'config': str(config_path.resolve()), 'state_dir': str(state_dir), 'at': t,
            'notifications': bool(cfg.get('mac_notifications', False)),
            'operator': str(cfg.get('operator') or 'the operator')}
    beat = read_json(state_dir / 'heartbeat.json')
    check = read_json(state_dir / 'heartbeat-check.json')
    stale = float(cfg.get('check_timeout_seconds', 1800)) + float(cfg.get('heartbeat_slack_seconds', 900))
    lock_pid = read_lock_pid(state_dir)
    beat_pid = beat.get('pid') if isinstance(beat, dict) else None
    snap['supervisor'] = {'lock_pid': lock_pid, 'heartbeat_pid': beat_pid,
                          'running': pid_alive(beat_pid) or pid_alive(lock_pid)}
    snap['heartbeat'] = {'at': beat.get('at') if isinstance(beat, dict) else None,
                         'age': t - float(beat.get('at') or 0) if isinstance(beat, dict) and beat.get('at') else None,
                         'stale_after': stale,
                         'paused': bool(beat.get('paused')) if isinstance(beat, dict) else None,
                         'watchdog_at': check.get('at') if isinstance(check, dict) else None,
                         'watchdog_alert': check.get('alert') if isinstance(check, dict) else None}
    try:
        db = open_readonly(state_dir)
    except (OSError, sqlite3.Error) as exc:
        snap['error'] = '%s: %s' % (type(exc).__name__, exc)
        return snap
    try:
        db.execute('BEGIN')
        snap.update(read_state(db, t, core.claude_projects_dir(cfg)))
        capacity = core.capacity.Capacity(supervisor=state_dir, project=cfg.get('project'))
        snap['capacity'] = []
        for provider in cfg.get('providers', {}):
            try:
                snap['capacity'].append(dict(capacity.snapshot(provider, read_only=True), provider=provider))
            except core.capacity.CapacityError as exc:
                snap['capacity'].append({'provider': provider, 'error': str(exc)})
        waiting = (['dispatch paused'] if snap['paused'] else [])
        if not snap['supervisor']['running']:
            waiting.append('supervisor not running')
        if snap['heartbeat']['age'] is None or snap['heartbeat']['age'] > stale:
            waiting.append('supervisor heartbeat unavailable or stale')
        waiting += [q['question'] or q['subject'] for q in snap['questions'] if q['since'] is None]
        snap['milestones'] = eta.estimate_milestones(cfg, snap['tasks'], snap['jobs'], t, waiting)
        snap['builds'] = playable_builds(cfg, snap['tasks'])
        snap['build'] = snap['builds'][-1] if snap['builds'] else None
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        snap['error'] = '%s: %s' % (type(exc).__name__, exc)
    finally:
        db.close()
    return snap


def setting(db, key):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row[0] if row else None


def read_answers(db, t):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'questions' not in tables or 'question_id' not in {r[1] for r in db.execute('PRAGMA table_info(jobs)')}:
        return None
    live = {r[0] for r in db.execute(
        "SELECT question_id FROM jobs WHERE kind='answer' AND state IN (%s)"
        % ','.join('?' * len(core.LIVE_JOB_STATES)), core.LIVE_JOB_STATES)}
    questions = [dict(r, age_seconds=t - (r['asked_at'] if r['asked_at'] is not None else t),
                      answer_job_running=r['id'] in live, past_sla=r['sla_at'] is not None)
                 for r in db.execute(
                     "SELECT id,task_id,state,asked_at,sla_at FROM questions WHERE state IN ('open','waiting') "
                     'ORDER BY asked_at,id')]
    answered = list(db.execute(
        "SELECT answered_by,asked_at,answered_at FROM questions WHERE state IN ('answered','overridden') "
        'AND answered_at>=? AND answered_at<=?', (t - 86400, t)))
    waits = [r['answered_at'] - r['asked_at'] for r in answered if r['asked_at'] is not None]
    counts = {by: sum(r['answered_by'] == by for r in answered) for by in ANSWER_SOURCES}
    assumptions = [dict(r) for r in db.execute(
        "SELECT task_id,answered_at,answer FROM questions WHERE assumed=1 AND state='answered' AND class='product' "
        'ORDER BY id')]
    return {'open': questions, 'answered_24h': counts,
            'median_answer_seconds': statistics.median(waits) if waits else None, 'assumptions': assumptions}


def read_state(db, t, claude_projects):
    out = {}
    out['paused'] = setting(db, 'paused') == '1'
    out['flaky_checks'] = core.check_records(db, 'flaky:', t)
    out['broken_checks'] = core.check_records(db, 'broken_check:', t)
    try:
        out['planner'] = json.loads(setting(db, 'planner_status') or 'null')
    except ValueError:
        out['planner'] = {'state': 'unreadable', 'reason': 'planner_status setting is not valid JSON'}
    counts = {state: 0 for state in core.TASK_STATES}
    for row in db.execute('SELECT state, COUNT(*) AS n FROM tasks GROUP BY state'):
        counts[row['state']] = row['n']
    out['task_counts'] = counts
    out['tasks'] = [dict(r) for r in db.execute(
        'SELECT id,title,provider,depends_on,owned_paths,state,updated_at,question,hold_reason,superseded_by,'
        'cooldown_until,approved_sha FROM tasks ORDER BY ord,id')]
    titles = {task['id']: task['title'] for task in out['tasks']}
    out['jobs'] = [dict(r) for r in db.execute("SELECT task_id,kind,started_at FROM jobs WHERE kind='build'")]
    placeholders = ','.join('?' * len(core.LIVE_JOB_STATES))
    out['live_jobs'] = [
        {'id': r['id'], 'task': r['task_id'], 'title': titles.get(r['task_id']), 'kind': r['kind'],
         'provider': r['provider'], 'state': r['state'], 'attempt': r['attempt'],
         'age': t - (r['started_at'] or r['created_at'] or t),
         'activity': core.job_activity(dict(r), claude_projects, t)}
        for r in db.execute('SELECT * FROM jobs WHERE state IN (%s) ORDER BY id' % placeholders, core.LIVE_JOB_STATES)]
    questions = [{'subject': r['id'], 'title': r['title'],
                  'question': '\n'.join(filter(None, (r['hold_reason'], r['question']))), 'since': r['updated_at']}
                 for r in db.execute("SELECT id, title, question, hold_reason, updated_at FROM tasks WHERE state='blocked' ORDER BY ord, id")]
    questions += [{'subject': task['id'], 'title': task['title'], 'question': task['hold_reason'],
                   'since': task['updated_at']} for task in out['tasks']
                  if task.get('hold_reason') and task['state'] not in ('done', 'superseded', 'blocked')]
    questions += [{'subject': 'provider ' + r['name'], 'title': 'authentication', 'question': r['question'], 'since': None}
                  for r in db.execute('SELECT name, question FROM providers WHERE auth_blocked ORDER BY name')]
    try:
        rejected = json.loads(setting(db, core.TASKS_REJECTED_KEY) or '{}')
    except ValueError:
        rejected = {}
    held = {task['id'] for task in out['tasks'] if task['state'] == 'blocked'
            and (task.get('hold_reason') or '').startswith(core.REJECTED_HOLD_PREFIX)}
    questions += [{'subject': label, 'title': 'tasks file', 'since': entry.get('at'),
                   'question': 'Tasks file rejected task %s: %s' % (label, entry.get('reason'))}
                  for label, entry in (rejected.items() if isinstance(rejected, dict) else ())
                  if isinstance(entry, dict) and label not in held]
    toolchain = setting(db, 'toolchain_question')
    if toolchain:
        questions.insert(0, {'subject': 'toolchain', 'title': 'toolchain', 'question': toolchain, 'since': None})
    for question in questions:
        question['kind'] = core.parse_supervisor_message(question['question'])['kind']
    out['questions'] = questions
    answers = read_answers(db, t)
    if answers is not None:
        out['answers'] = answers
    midnight = local_midnight(t)
    out['merges'] = [dict(r) for r in db.execute(
        "SELECT id, title, pr_number, pr_url, merged_sha, updated_at FROM tasks WHERE state='done' "
        "AND (pr_url IS NOT NULL OR pr_number IS NOT NULL) AND updated_at>=? AND updated_at<=? "
        "ORDER BY updated_at DESC, id DESC", (midnight, t))]
    out['interventions'] = core.intervention_days(core.intervention_rows(db, core.local_day_start(t, 6)), t, 7)
    out['check_jobs'] = [dict(r) for r in db.execute(
        "SELECT id,task_id,kind,state,started_at,created_at FROM checks WHERE state IN ('running','finished') ORDER BY id")]
    digest = next((r for r in db.execute('SELECT at,message FROM events WHERE at>=? ORDER BY id DESC', (midnight,))
                   if core.parse_supervisor_message(r['message'])['event'] == 'digest'), None)
    out['digest'] = None
    if digest:
        message = core.parse_supervisor_message(digest['message'])
        summary, path = message['digest_summary'], message['digest_path']
        numbers = [(label.strip(), int(n)) for n, label in re.findall(r'(\d+) ([^,;]+)', summary)]
        out['digest'] = {'at': digest['at'], 'summary': summary, 'path': path, 'numbers': numbers}
    return out


def playable_builds(config, tasks):
    bundle = config.get('bundle') or {}
    paths = bundle.get('playtest_paths', [])
    state = Path(config['state_dir']).expanduser()
    releases = state / 'releases'
    if not paths or not releases.is_dir():
        return []
    by_id = {task['id']: task for task in tasks}
    builds = []
    for path in releases.iterdir():
        sha = path.name
        if not core.SHA_RE.fullmatch(sha) or path.is_symlink() or not (path / 'web' / 'index.html').is_file():
            continue
        metadata = read_json(path / 'build.json')
        if not isinstance(metadata, dict) or metadata.get('candidate_sha') != sha:
            continue
        task = by_id.get(metadata.get('task'))
        if not task or task['state'] != 'done' or task.get('approved_sha') != sha:
            continue
        if eta.category(task, paths) != 'ui':
            continue
        instructions = 'python3 -m http.server 8000 --bind 127.0.0.1 --directory %s\nThen visit http://127.0.0.1:8000/' % shlex.quote(str(path.resolve() / 'web'))
        builds.append({'sha': sha, 'path': str(path), 'instructions': instructions,
                       'exported_at': (path / 'build.json').stat().st_mtime})
    return sorted(builds, key=lambda build: (build['exported_at'], build['sha']))


def pr_link(merge):
    label = '#%s' % merge['pr_number'] if merge.get('pr_number') else 'PR'
    url = merge.get('pr_url') or ''
    if url.startswith(('https://', 'http://')):
        return '<a href="%s">%s</a>' % (esc(url), esc(label))
    return esc(label if merge.get('pr_number') else '-')


def render_health(snap):
    sup, beat = snap['supervisor'], snap['heartbeat']
    pid = sup['heartbeat_pid'] or sup['lock_pid']
    rows = []
    rows.append(('Supervisor', '<span class="%s">%s</span>' % (
        'ok' if sup['running'] else 'bad', 'running (pid %s)' % esc(pid) if sup['running'] else
        'not running' + (' (last pid %s)' % esc(pid) if pid else ''))))
    if beat['age'] is None:
        rows.append(('Heartbeat', '<span class="bad">none recorded</span>'))
    else:
        fresh = beat['age'] <= beat['stale_after']
        rows.append(('Heartbeat', '<span class="%s">%s ago</span> <span class="muted">(stale after %s; %s)</span>' % (
            'ok' if fresh else 'bad', esc(duration(beat['age'])), esc(duration(beat['stale_after'])), esc(core.iso(beat['at'])))))
    paused = snap.get('paused') if 'paused' in snap else beat['paused']
    rows.append(('Dispatch', '<span class="warn">paused</span>' if paused else '<span class="ok">active</span>'))
    if beat['watchdog_at']:
        alert = beat['watchdog_alert']
        rows.append(('Watchdog', '<span class="%s">%s</span> <span class="muted">(checked %s)</span>' % (
            'bad' if alert else 'ok', safe_text(alert or 'ok'), esc(core.iso(beat['watchdog_at'])))))
    else:
        rows.append(('Watchdog', '<span class="muted">no check recorded</span>'))
    planner = snap.get('planner')
    if planner:
        rows.append(('Planner', '<b>%s</b> %s' % (safe_text(planner.get('state')), safe_text(planner.get('reason')))))
    else:
        rows.append(('Planner', '<span class="muted">no snapshot published</span>'))
    return '<table>%s</table>' % ''.join('<tr><th>%s</th><td>%s</td></tr>' % (esc(k), v) for k, v in rows)


def render_table(headers, rows, empty):
    if not rows:
        return '<p class="muted">%s</p>' % esc(empty)
    head = ''.join('<th>%s</th>' % esc(h) for h in headers)
    body = ''.join('<tr>%s</tr>' % ''.join('<td>%s</td>' % c for c in row) for row in rows)
    return '<table><tr>%s</tr>%s</table>' % (head, body)


def eta_text(milestone):
    if milestone['complete']:
        return 'complete'
    if milestone['eta'] is None:
        return 'unknown: ' + '; '.join(milestone['reasons'])
    return '%s – %s (%s – %s remaining)' % (
        core.iso(milestone['eta'][0]), core.iso(milestone['eta'][1]),
        duration(milestone['seconds'][0]), duration(milestone['seconds'][1]))


def sparkline(counts):
    top = max(counts) if counts else 0
    return ''.join('\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588'[min(7, n * 7 // top)] if top else '\u2581' for n in counts)


def render_interventions(days):
    counts = [d['count'] for d in days]
    head = '<p>7-day trend <span title="oldest to today">%s</span> &middot; total %d &middot; today %d</p>' % (
        esc(sparkline(counts)), sum(counts), counts[-1] if counts else 0)
    return head + render_table(
        ['Day', 'Interventions', 'Causes'],
        [[esc(d['day']), esc(d['count']), esc(', '.join('%s %d' % kv for kv in d['causes'].items()) or '-')]
         for d in reversed(days)], 'No interventions recorded.')


def render_project(snap):
    parts = ['<section><h2>%s</h2><p class="muted">%s &middot; state %s</p>' % (
        safe_text(snap['name']), safe_text(snap['config']), safe_text(snap['state_dir']))]
    if snap.get('error'):
        parts.append('<p class="bad">State unavailable: %s</p>' % safe_text(snap['error']))
    parts.append('<h3>Milestones</h3>' + render_table(
        ['Milestone', 'ETA (median – p75)', 'Remaining steps', 'Critical path'],
        [[safe_text(m['name']), safe_text(eta_text(m)),
          '<br>'.join(safe_text('%s: %s (%s)' % (step['id'], step['title'], step['state']))
                      for step in m['remaining_steps']) or 'None',
          safe_text(' → '.join(m['critical_path'])) or 'None'] for m in snap.get('milestones', [])],
        'Milestone state unavailable.' if snap.get('error') else 'No milestones configured.'))
    build = snap.get('build')
    if build:
        parts.append('<p><b>Playable build %s</b> (checked export; awaiting human playtest)</p><pre>%s</pre>' % (
            esc(build['sha'][:12]), safe_text(build['instructions'])))
    questions = snap.get('questions', [])
    answers = snap.get('answers')
    tracked = {q['task_id']: q for q in (answers or {}).get('open', [])}

    def question_details(q):
        row = tracked.get(q['subject'])
        if not row:
            age = duration(snap['at'] - q['since']) if q.get('since') is not None else '-'
            return [esc(age), '']
        status = ('waiting for %s' % snap.get('operator', 'the operator') if row['state'] == 'waiting'
                  else 'answer job running' if row['answer_job_running'] else 'answer job pending')
        return [esc(duration(row['age_seconds'])), esc(status + ('; past SLA' if row['past_sla'] else ''))]

    parts.append('<h3>Waiting on %s (%d)</h3>' % (esc(snap.get('operator', 'the operator')), len(questions)) + render_table(
        ['Subject', 'Age', 'Status', 'Question'] if answers is not None else ['Subject', 'Question'],
        [['<b>%s</b><br><span class="muted">%s</span>' % (safe_text(q['subject']), safe_text(q['title']))]
         + (question_details(q) if answers is not None else [])
         + ['<pre>%s</pre>' % safe_text(q['question'] or '(no question recorded)')] for q in questions],
        'State unavailable.' if snap.get('error') else 'Nothing waiting.'))
    if answers is not None:
        counts, median = answers['answered_24h'], answers['median_answer_seconds']
        parts.append('<p>Questions answered in 24h: %s; median time to answer %s</p>' % (
            esc(', '.join('%d by %s' % (counts[by], by.replace('_', ' ')) for by in ANSWER_SOURCES)),
            esc('n/a' if median is None else duration(median))))
        harness = shlex.quote(str(HARNESS / 'autopilot.py'))
        parts.append('<h3>Assumptions (assumed, revisit) (%d)</h3>' % len(answers['assumptions']) + render_table(
            ['Task', 'Assumed', 'Answer', 'Override'],
            [[safe_text(a['task_id']), esc(core.iso(a['answered_at'])), '<pre>%s</pre>' % safe_text(a['answer'] or ''),
              '<pre>%s</pre>' % safe_text('python3 %s --config %s override %s "ANSWER"' % (
                  harness, shlex.quote(snap['config']), shlex.quote(a['task_id'])))]
             for a in answers['assumptions']], 'No assumed answers.'))
    parts.append('<h3>Merged today (%d)</h3>' % len(snap.get('merges', [])) + render_table(
        ['Task', 'PR', 'Merge', 'When'],
        [['%s <span class="muted">%s</span>' % (esc(m['id']), safe_text(m['title'])), pr_link(m),
          esc((m['merged_sha'] or '-')[:12]), esc(core.iso(m['updated_at']))] for m in snap.get('merges', [])],
        'State unavailable.' if snap.get('error') else 'No merges today.'))
    jobs = snap.get('live_jobs', [])
    parts.append('<h3>Running</h3><p>Live jobs (%d)</p>' % len(jobs) + render_table(
        ['Job', 'Task', 'Kind', 'Provider', 'State', 'Attempt', 'Age', 'Last activity'],
        [[esc(j['id']), '%s <span class="muted">%s</span>' % (esc(j['task']), safe_text(j['title'])), esc(j['kind']),
          esc(j['provider']), esc(j['state']), esc(j['attempt']), esc(duration(j['age'])),
          '%s ago<br><span class="muted">%s</span>' % (esc(duration(j['activity']['age_seconds'])),
                                                       safe_text(j['activity']['evidence']))] for j in jobs],
        'State unavailable.' if snap.get('error') else 'No live jobs.'))
    parts.append(render_table(
        ['Check', 'Task', 'Kind', 'State', 'Age'],
        [[esc(j['id']), esc(j['task_id']), esc(j['kind']), esc(j['state']),
          esc(duration(snap['at'] - (j['started_at'] or j['created_at'] or snap['at'])))]
         for j in snap.get('check_jobs', [])], 'No active checks.'))
    if 'interventions' in snap:
        parts.append('<h3>Operator interventions</h3>' + render_interventions(snap['interventions']))
    parts.append('<h3>Harness health</h3>' + render_health(snap))
    capacity_rows = []
    for provider in snap.get('capacity', []):
        if provider.get('error'):
            capacity_rows.append([safe_text(provider['provider']), safe_text(provider['error'])] + [''] * 6)
        for share in provider.get('supervisors', []):
            capacity_rows.append([
                safe_text(provider['provider']), safe_text('%s (%s)' % (share['project'], share['supervisor'])),
                esc(share['priority']), safe_text('%d/%s' % (
                    share['active_jobs'], share['share_limit'] if share['share_limit'] is not None else 'unlimited')),
                esc(share['reserved_min']), 'yes' if share['ready'] else 'no', esc(share['deferrals']),
                safe_text(share['reservation_reason'] or (
                    share['last_deferral']['reason'] if share['last_deferral'] else ''))])
    parts.append('<h3>Machine capacity shares</h3>' + render_table(
        ['Provider', 'Supervisor', 'Priority', 'Active/share', 'Reserved minimum', 'Ready', 'Deferrals', 'Reason'],
        capacity_rows, 'No supervisor shares published.'))
    parts.append('<h3>Broken checks</h3>' + render_table(
        ['Command', 'Signature', 'Evidence'],
        [[safe_text(' '.join(e['command'])), safe_text(e['signature']),
          '<pre>%s</pre>' % safe_text(json.dumps(e['evidence']))]
         for e in snap.get('broken_checks', []) if e['active']], 'No broken checks.'))
    parts.append('<h3>Flaky checks</h3>' + render_table(
        ['Test', 'Command', 'Occurrences', 'Last 24 hours', 'Evidence'],
        [[safe_text(e['test']), safe_text(' '.join(e['command'])), esc(e['count']), esc(len(e['recent'])),
          '<pre>%s</pre>' % safe_text(json.dumps(e['evidence']))]
         for e in snap.get('flaky_checks', [])], 'No flaky checks recorded.'))
    counts = snap.get('task_counts', {})
    parts.append('<p>%s</p>' % safe_text(', '.join('%s: %d' % (state, n) for state, n in counts.items())))
    digest = snap.get('digest')
    if digest:
        tiles = ''.join('<div class="tile"><b>%d</b>%s</div>' % (n, esc(label)) for label, n in digest['numbers'])
        parts.append('<p>Today&#39;s digest</p><div class="tiles">%s</div><p class="muted">%s</p>' % (
            tiles or '<pre>%s</pre>' % safe_text(digest['summary']), esc(core.iso(digest['at']))))
    parts.append('</section>')
    return ''.join(parts)


def snapshots(config_paths, t):
    result = []
    for path in config_paths:
        try:
            result.append(project_snapshot(path, t))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result.append({'name': str(path), 'config': str(Path(path).expanduser().resolve()),
                           'state_dir': '?', 'at': t, 'error': '%s: %s' % (type(exc).__name__, exc),
                           'supervisor': {'running': False, 'heartbeat_pid': None, 'lock_pid': None},
                           'heartbeat': {'at': None, 'age': None, 'stale_after': 0, 'paused': None,
                                         'watchdog_at': None, 'watchdog_alert': None}})
    return result


def brief(projects):
    lines = []
    for snap in projects[:8]:
        if snap.get('error'):
            line = '%s | status unavailable: %s' % (snap['name'], snap['error'])
        else:
            goals = '; '.join('%s: %s; steps %s' % (
                m['name'], eta_text(m), ', '.join(s['id'] for s in m['remaining_steps']) or 'none')
                for m in snap['milestones']) or 'none configured'
            questions = '; '.join('%s: %s' % (q['subject'], q['question']) for q in snap['questions']) or 'nothing'
            merged = ', '.join(m['id'] for m in snap['merges']) or 'none'
            running = ', '.join('%s %s/%s' % (j['task'], j['kind'], j['provider']) for j in snap['live_jobs'])
            checks = ', '.join('%s %s check' % (j['task_id'], j['kind']) for j in snap['check_jobs'])
            age = snap['heartbeat']['age']
            health = 'running' if snap['supervisor']['running'] else 'not running'
            health += '; heartbeat ' + ('missing' if age is None else duration(age) + ' old')
            if age is not None and age > snap['heartbeat']['stale_after']:
                health += ' (stale)'
            if snap['heartbeat']['watchdog_alert']:
                health += '; ' + snap['heartbeat']['watchdog_alert']
            if snap['paused']:
                health += '; dispatch paused'
            broken = [e for e in snap.get('broken_checks', []) if e['active']]
            if broken:
                health += '; MAIN BROKEN: ' + ', '.join(' '.join(e['command']) for e in broken)
            flaky = snap.get('flaky_checks', [])
            if flaky:
                health += '; flaky: ' + ', '.join('%s x%d (24h %d)' % (e['test'], e['count'], len(e['recent'])) for e in flaky)
            line = '%s | Milestones: %s | Waiting on %s: %s | Merged today: %s | Running: %s | Harness health: %s' % (
                snap['name'], goals, snap.get('operator', 'the operator'), questions, merged, ', '.join(v for v in (running, checks) if v) or 'none', health)
        lines.append(' '.join(core.redact(line).splitlines()))
    if len(projects) > 8:
        lines.append('%d more projects; use status for the full dashboard.' % (len(projects) - 8))
    return '\n'.join(lines)


def combined_interventions(projects):
    merged = {}
    for snap in projects:
        for d in snap.get('interventions') or []:
            entry = merged.setdefault(d['day'], {'day': d['day'], 'count': 0, 'causes': {}})
            entry['count'] += d['count']
            for cause, n in d['causes'].items():
                entry['causes'][cause] = entry['causes'].get(cause, 0) + n
    days = [merged[k] for k in sorted(merged)][-7:]
    for d in days:
        d['causes'] = dict(sorted(d['causes'].items(), key=lambda kv: (-kv[1], kv[0])))
    return days


def render(config_paths, t=None, refresh=None, projects=None):
    t = time.time() if t is None else t
    projects = snapshots(config_paths, t) if projects is None else projects
    sections = [render_project(snap) for snap in projects]
    combined = combined_interventions(projects)
    if combined:
        sections.insert(0, '<section><h2>Operator interventions across projects</h2>%s</section>'
                        % render_interventions(combined))
    meta = '<meta http-equiv="refresh" content="%d">' % refresh if refresh else ''
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            '%s<title>Autopilot status</title><style>%s</style></head><body><h1>Autopilot status</h1>'
            '<p class="muted">Generated %s</p>%s</body></html>\n') % (meta, STYLE, esc(core.iso(t)), ''.join(sections))


def write_html(config_paths, output):
    output = Path(output)
    tmp = output.with_name(output.name + '.tmp')
    tmp.write_text(render(config_paths))
    os.replace(tmp, output)
    return output


def write_atomic(path, text):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(text)
    os.replace(temporary, path)


def notification_events(projects, record):
    pending = record.setdefault('pending', [])
    saved = record.setdefault('projects', {})

    def enqueue(identity, snap, text):
        if not any(event['id'] == identity for event in pending):
            pending.append({'id': identity, 'config': snap['config'],
                            'title': core.redact(snap['name']), 'text': core.redact(text)})

    for snap in projects:
        if snap.get('error'):
            continue
        old = saved.setdefault(snap['config'], {'milestones': {}})
        goals = old['milestones']
        for goal in snap['milestones']:
            key = hashlib.sha256(json.dumps([goal['name'], sorted(set(goal['tasks']))]).encode()).hexdigest()
            previous = goals.get(key)
            if snap['notifications'] and previous and not previous['complete'] and goal['complete']:
                enqueue(snap['config'] + ':' + key + ':complete', snap, 'Milestone complete: ' + goal['name'])
            slip = eta.slipped(previous, goal)
            if snap['notifications'] and slip:
                enqueue(snap['config'] + ':' + key + ':slip:' + str(snap['at']), snap,
                        'Milestone ETA slipped by more than 50%%: %s. %s' % (goal['name'], eta_text(goal)))
            if previous is None or previous['complete'] or goal['complete'] or not goal['eta'] \
                    or previous.get('eta_upper') is None or (snap['notifications'] and slip):
                goals[key] = {'complete': goal['complete'], 'at': snap['at'],
                              'eta_upper': goal['eta'][1] if goal['eta'] else None}
        seen_builds = set(old.get('builds', []))
        for build in snap.get('builds', []):
            if snap['notifications'] and 'builds' in old and build['sha'] not in seen_builds:
                enqueue(snap['config'] + ':build:' + build['sha'], snap,
                        'Playable build exported (%s). %s' % (build['sha'][:12], build['instructions']))
            seen_builds.add(build['sha'])
        old['builds'] = sorted(seen_builds)
    return record


def notify(title, text):
    script = 'on run argv\n display notification (item 2 of argv) with title (item 1 of argv)\nend run'
    try:
        result = subprocess.run(['osascript', '-e', script, title, text], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def valid_notification_record(record):
    if not isinstance(record, dict) or record.get('version') != 1 \
            or not isinstance(record.get('projects'), dict) or not isinstance(record.get('pending'), list):
        return False
    for project in record['projects'].values():
        if not isinstance(project, dict) or not isinstance(project.get('milestones'), dict) \
                or not isinstance(project.get('builds'), list) \
                or not all(isinstance(sha, str) for sha in project['builds']):
            return False
        for goal in project['milestones'].values():
            if not isinstance(goal, dict) or not isinstance(goal.get('complete'), bool) \
                    or not isinstance(goal.get('at'), (int, float)) \
                    or (goal.get('eta_upper') is not None and not isinstance(goal['eta_upper'], (int, float))):
                return False
    return all(isinstance(event, dict) and all(isinstance(event.get(key), str)
                                             for key in ('id', 'config', 'title', 'text'))
               for event in record['pending'])


def tick(config_paths, output, t=None):
    output = Path(output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.with_name(output.name + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        t = time.time() if t is None else t
        projects = snapshots(config_paths, t)
        write_atomic(output, render(config_paths, t=t, refresh=TICK_SECONDS, projects=projects))
        state = output.with_name(output.name + '.notifications.json')
        if state.exists():
            record = read_json(state)
            if not valid_notification_record(record):
                raise ValueError('notification record unreadable; preserved at %s' % state)
        else:
            record = {'version': 1, 'projects': {}, 'pending': []}
        notification_events(projects, record)
        write_atomic(state, json.dumps(record))
        enabled = {snap['config'] for snap in projects if not snap.get('error') and snap['notifications']}
        deliveries = [event for event in record['pending'] if event['config'] in enabled]
        for event in deliveries[:5]:
            if notify(event['title'], event['text']):
                record['pending'].remove(event)
                write_atomic(state, json.dumps(record))
    return output


def install(config_paths, output, label='com.autopilot.dashboard'):
    configs = [str(Path(path).expanduser().resolve()) for path in config_paths]
    output = Path(output).expanduser().resolve()
    tick(configs, output)
    args = [sys.executable, str(Path(__file__).absolute())]
    for config in configs:
        args.extend(['--config', config])
    args.extend(['tick', '--output', str(output)])
    definition = {'Label': label, 'ProgramArguments': args, 'RunAtLoad': True,
                  'StartInterval': TICK_SECONDS, 'ProcessType': 'Background',
                  'StandardOutPath': str(output.with_name(output.name + '.stdout.log')),
                  'StandardErrorPath': str(output.with_name(output.name + '.stderr.log'))}
    path = Path.home() / 'Library' / 'LaunchAgents' / (label + '.plist')
    payload = plistlib.dumps(definition)
    service = 'gui/%d/%s' % (os.getuid(), label)
    loaded = subprocess.run(['launchctl', 'print', service], capture_output=True, timeout=30).returncode == 0
    same = path.is_file() and path.read_bytes() == payload
    if loaded and same:
        return path
    if loaded:
        subprocess.run(['launchctl', 'bootout', service], check=True, capture_output=True, timeout=30)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_bytes(payload)
    temporary.chmod(0o600)
    os.replace(temporary, path)
    subprocess.run(['launchctl', 'bootstrap', 'gui/%d' % os.getuid(), str(path)], check=True,
                   capture_output=True, timeout=30)
    return path


def make_server(config_paths, port=0):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            port = self.server.server_address[1]
            if self.headers.get('Host') not in ('127.0.0.1:%d' % port, 'localhost:%d' % port):
                self.send_error(403)
                return
            if self.path.split('?')[0] not in ('/', '/index.html'):
                self.send_error(404)
                return
            body = render(config_paths, refresh=60).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    return http.server.ThreadingHTTPServer(('127.0.0.1', port), Handler)


def serve(config_paths, port=0):
    server = make_server(config_paths, port)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda signum, frame: stop.set())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print('serving http://127.0.0.1:%d/' % server.server_address[1], flush=True)
    try:
        while not stop.wait(1):
            pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog='dashboard.py', description='Render a read-only status dashboard across projects')
    ap.add_argument('--config', action='append', required=True, help='project config.json; repeat for more projects')
    sub = ap.add_subparsers(dest='command', required=True)
    once = sub.add_parser('once', help='write the dashboard HTML once')
    once.add_argument('--output', required=True)
    update = sub.add_parser('tick', help='refresh dashboard health, milestone ETAs and push updates')
    update.add_argument('--output', required=True)
    service = sub.add_parser('install', help='write and load the two-minute dashboard LaunchAgent')
    service.add_argument('--output', default=str(Path.home() / 'Library/Application Support/Autopilot/dashboard.html'))
    service.add_argument('--label', default='com.autopilot.dashboard', help='LaunchAgent label')
    status = sub.add_parser('status', help='show milestones, operator questions and progress')
    status.add_argument('--brief', action='store_true', help='print fewer than ten lines across projects')
    srv = sub.add_parser('serve', help='serve on 127.0.0.1, regenerating on each request')
    srv.add_argument('--port', type=int, default=0, help='default: a random free port')
    args = ap.parse_args(argv)
    if args.command == 'once':
        print('wrote %s' % write_html(args.config, args.output))
        return 0
    if args.command == 'serve':
        return serve(args.config, args.port)
    if args.command == 'status':
        projects = snapshots(args.config, time.time())
        if args.brief:
            print(brief(projects))
        else:
            for project in projects:
                print(brief([project]).replace(' | ', '\n  '))
        return 0
    try:
        if args.command == 'install':
            print('installed %s' % install(args.config, args.output, args.label))
        else:
            print('wrote %s' % tick(args.config, args.output))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print('dashboard: %s' % core.redact(str(exc)), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
