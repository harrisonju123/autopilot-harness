from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def label(cfg):
    return cfg.get('heartbeat_label') or 'com.autopilot.%s.heartbeat' % cfg['project']


def notify(text, title='Autopilot'):
    script = 'on run argv\n display notification (item 2 of argv) with title (item 1 of argv)\nend run'
    try:
        subprocess.run(['osascript', '-e', script, title, text[:200]], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def problems(beat, t, stale_seconds, paused_since, paused_alert_seconds):
    if not beat:
        return ['no supervisor heartbeat has been recorded']
    if not pid_alive(beat.get('pid')):
        return ['the supervisor (pid %s) is not running' % beat.get('pid')]
    found = []
    age = t - float(beat.get('at', 0))
    if age > stale_seconds:
        found.append('the supervisor heartbeat is %d min old' % (age // 60))
    if paused_since and t - paused_since > paused_alert_seconds:
        found.append('dispatch has been paused for %d h' % ((t - paused_since) // 3600))
    return found


def check(config_path, t=None):
    cfg = json.loads(Path(config_path).read_text())
    state_dir = Path(cfg['state_dir']).expanduser()
    t = time.time() if t is None else t
    stale = float(cfg.get('check_timeout_seconds', 1800)) + float(cfg.get('heartbeat_slack_seconds', 900))
    paused_alert = float(cfg.get('paused_alert_seconds', 21600))
    record_path = state_dir / 'heartbeat-check.json'
    record = read_json(record_path) or {}
    beat = read_json(state_dir / 'heartbeat.json')
    paused_since = record.get('paused_since') if beat and beat.get('paused') else None
    if beat and beat.get('paused') and not paused_since:
        paused_since = t
    found = problems(beat, t, stale, paused_since, paused_alert)
    alert = '; '.join(found) or None
    if alert and alert != record.get('alert'):
        notify('Supervisor problem: ' + alert, cfg.get('display_name', cfg.get('project', 'Autopilot')))
    elif not alert and record.get('alert'):
        notify('Supervisor recovered', cfg.get('display_name', cfg.get('project', 'Autopilot')))
    record = {'at': t, 'alert': alert, 'paused_since': paused_since}
    tmp = record_path.with_name(record_path.name + '.tmp')
    tmp.write_text(json.dumps(record))
    os.replace(tmp, record_path)
    return found


def install(config_path):
    config_path = Path(config_path).resolve()
    cfg = json.loads(config_path.read_text())
    state_dir = Path(cfg['state_dir']).expanduser()
    plist = {
        'Label': label(cfg),
        'ProgramArguments': [sys.executable, str(Path(__file__).absolute()), '--config', str(config_path), 'check'],
        'StartInterval': int(cfg.get('heartbeat_interval_seconds', 600)),
        'RunAtLoad': True,
        'ProcessType': 'Background',
        'StandardOutPath': str(state_dir / 'heartbeat.stdout.log'),
        'StandardErrorPath': str(state_dir / 'heartbeat.stderr.log'),
    }
    path = Path.home() / 'Library/LaunchAgents' / (label(cfg) + '.plist')
    data = plistlib.dumps(plist)
    domain = 'gui/%d' % os.getuid()
    if path.exists() and path.read_bytes() != data:
        subprocess.run(['launchctl', 'bootout', '%s/%s' % (domain, label(cfg))], capture_output=True)
    path.write_bytes(data)
    loaded = subprocess.run(['launchctl', 'print', '%s/%s' % (domain, label(cfg))], capture_output=True).returncode == 0
    if not loaded:
        subprocess.run(['launchctl', 'bootstrap', domain, str(path)], check=True)
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(prog='heartbeat.py')
    ap.add_argument('--config', required=True)
    ap.add_argument('command', choices=['check', 'install'])
    args = ap.parse_args(argv)
    if args.command == 'install':
        print('installed %s' % install(args.config))
        return 0
    found = check(args.config)
    print('%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), '; '.join(found) or 'ok'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
