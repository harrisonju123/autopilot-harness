from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


class CapacityError(Exception):
    pass


def sample_cpu_idle():
    try:
        result = subprocess.run(['top', '-l', '2', '-n', '0', '-s', '1'],
                                capture_output=True, text=True, timeout=5,
                                env=dict(os.environ, LC_ALL='C'))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CapacityError('CPU idle sampling unavailable: %s' % exc) from exc
    samples = re.findall(r'^CPU usage:.*,\s+([0-9]+(?:\.[0-9]+)?)% idle\s*$', result.stdout, re.MULTILINE)
    if result.returncode or len(samples) != 2:
        raise CapacityError('CPU idle sampling returned no measured interval')
    idle = float(samples[-1])
    if not 0 <= idle <= 100:
        raise CapacityError('CPU idle sampling returned an invalid percentage')
    return idle


def process_table():
    try:
        result = subprocess.run(['ps', '-ww', '-Ao', 'pid=,stat=,lstart=,command='],
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CapacityError('process inspection unavailable: %s' % exc) from exc
    if result.returncode or not result.stdout.strip():
        raise CapacityError('process inspection unavailable')
    table = {}
    for line in result.stdout.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7 or not parts[0].isdigit():
            raise CapacityError('process inspection returned an invalid identity')
        if not parts[1].startswith('Z'):
            table[int(parts[0])] = {'start': ' '.join(parts[2:7]), 'command': parts[7] if len(parts) > 7 else ''}
    return table


class Capacity:
    def __init__(self, home=None, lock_timeout=1.0, supervisor=None, project=None):
        self.home = Path(home if home is not None else os.environ.get(
            'AUTOPILOT_HOME', Path.home() / 'Library/Application Support/Autopilot')).expanduser().resolve()
        self.path = self.home / 'capacity.json'
        self.lock_timeout = lock_timeout
        self.supervisor = str(Path(supervisor).resolve()) if supervisor is not None else None
        self.project = project

    @contextlib.contextmanager
    def locked(self):
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            with (self.home / 'capacity.lock').open('a') as lock:
                deadline = time.monotonic() + self.lock_timeout
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise CapacityError('machine capacity lock busy')
                        time.sleep(0.02)
                try:
                    if self.path.exists():
                        state = json.loads(self.path.read_text())
                    else:
                        state = {'version': 1, 'jobs': {}, 'providers': {}, 'feedback': {}}
                    self.validate(state)
                    yield state
                    with tempfile.NamedTemporaryFile(mode='w', dir=self.home, prefix='capacity-', delete=False) as out:
                        temporary = Path(out.name)
                        try:
                            json.dump(state, out, indent=2, sort_keys=True, allow_nan=False)
                            out.flush()
                            os.fsync(out.fileno())
                            os.replace(temporary, self.path)
                        finally:
                            temporary.unlink(missing_ok=True)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise CapacityError('machine capacity unavailable: %s' % exc) from exc

    def validate(self, state):
        if not isinstance(state, dict) or type(state.get('version')) is not int or state['version'] != 1:
            raise CapacityError('unsupported machine capacity file')
        for key in ('jobs', 'providers', 'feedback'):
            if not isinstance(state.get(key), dict):
                raise CapacityError('invalid machine capacity %s' % key)
        limit = state.get('machine_max_per_provider', 0)
        limits = limit.values() if isinstance(limit, dict) else [limit]
        if any(type(value) is not int or value < 0 for value in limits):
            raise CapacityError('machine_max_per_provider must contain nonnegative integers')
        if not isinstance(state.get('supervisors', {}), dict):
            raise CapacityError('invalid machine supervisors')
        for record in state.get('supervisors', {}).values():
            if not isinstance(record, dict) or not isinstance(record.get('project'), str):
                raise CapacityError('invalid machine supervisor')
            if type(record.get('priority', 0)) is not int:
                raise CapacityError('supervisor priority must be an integer')
            minimum = record.get('reserved_min_per_provider', {})
            values = minimum.values() if isinstance(minimum, dict) else [minimum]
            if any(type(value) is not int or value < 0 for value in values):
                raise CapacityError('supervisor reservations must contain nonnegative integers')
            if not isinstance(record.get('ready', {}), dict) or any(
                    type(value) is not bool for value in record.get('ready', {}).values()):
                raise CapacityError('invalid supervisor readiness')
            if not isinstance(record.get('deferrals', {}), dict):
                raise CapacityError('invalid supervisor deferrals')
            for value in record.get('deferrals', {}).values():
                if (not isinstance(value, dict) or type(value.get('count')) is not int or value['count'] < 0
                        or not isinstance(value.get('reason'), str)
                        or type(value.get('at')) not in (int, float) or not 0 <= value['at'] < float('inf')):
                    raise CapacityError('invalid supervisor deferral')
        limit = state.get('load_limit', 1)
        if type(limit) not in (int, float) or not 0 < limit < float('inf'):
            raise CapacityError('load_limit must be a finite positive number')
        minimum = state.get('min_idle_pct', 15)
        if type(minimum) not in (int, float) or not 0 <= minimum <= 100:
            raise CapacityError('min_idle_pct must be a finite percentage from 0 to 100')
        if 'cpu_idle' in state:
            sample = state['cpu_idle']
            if (not isinstance(sample, dict) or type(sample.get('sampled_at')) not in (int, float)
                    or not 0 <= sample['sampled_at'] < float('inf')
                    or not {'idle_pct', 'previous_idle_pct', 'error'} <= sample.keys()
                    or sample['error'] is not None and not isinstance(sample['error'], str)):
                raise CapacityError('invalid CPU idle sample')
            for field in ('idle_pct', 'previous_idle_pct'):
                value = sample.get(field)
                if value is not None and (type(value) not in (int, float) or not 0 <= value <= 100):
                    raise CapacityError('invalid CPU idle percentage')
            if sample['idle_pct'] is None and (not sample['error'] or sample['previous_idle_pct'] is not None):
                raise CapacityError('invalid CPU idle failure')
        for key, job in state['jobs'].items():
            if not isinstance(job, dict) or not isinstance(job.get('provider'), str) or job.get('job_dir') != key:
                raise CapacityError('invalid machine capacity job')
        for value in state['providers'].values():
            if not isinstance(value, dict):
                raise CapacityError('invalid machine provider capacity')
            for field in ('effective_limit', 'high_water', 'recovery_limit'):
                if field in value and (type(value[field]) is not int or value[field] < 1):
                    raise CapacityError('invalid machine provider %s' % field)
            until = value.get('backoff_until', 0)
            if type(until) not in (int, float) or not 0 <= until < float('inf'):
                raise CapacityError('invalid machine provider backoff')

    @contextlib.contextmanager
    def gate_in_progress(self, pid):
        self.home.mkdir(parents=True, exist_ok=True)
        path = self.home / 'gate-in-progress.json'
        with path.open('a+') as marker:
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                marker.seek(0)
                marker.truncate()
                json.dump({'pid': pid}, marker)
                marker.flush()
                os.fsync(marker.fileno())
                yield marker
            finally:
                path.unlink(missing_ok=True)

    def gate_status(self):
        try:
            with (self.home / 'gate-in-progress.json').open() as marker:
                try:
                    fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return None
                except BlockingIOError:
                    record = json.load(marker)
                    if not isinstance(record, dict) or type(record.get('pid')) is not int or record['pid'] < 1:
                        raise CapacityError('invalid gate-in-progress marker')
                    return record
        except FileNotFoundError:
            return None

    def cpu_idle(self, state, read_only=False):
        previous = state.get('cpu_idle', {})
        if read_only or 0 <= time.time() - previous.get('sampled_at', float('-inf')) < 30:
            return previous
        try:
            idle, error = sample_cpu_idle(), None
        except CapacityError as exc:
            idle, error = None, str(exc)
        sampled_at = time.time()
        with self.locked() as current:
            previous = current.get('cpu_idle', {})
            if 0 <= sampled_at - previous.get('sampled_at', float('-inf')) < 30:
                return previous
            sample = {'sampled_at': sampled_at, 'idle_pct': idle, 'error': error,
                      'previous_idle_pct': previous.get('idle_pct') if idle is not None else None}
            current['cpu_idle'] = sample
            return sample

    def admission(self, essential=False, read_only=False):
        try:
            try:
                state = json.loads(self.path.read_text())
            except FileNotFoundError:
                state = {'version': 1, 'jobs': {}, 'providers': {}, 'feedback': {}}
            self.validate(state)
            load = os.getloadavg()[0]
            cpus = os.cpu_count()
            if type(cpus) is not int or cpus < 1 or not 0 <= load < float('inf'):
                raise CapacityError('machine load unavailable')
            limit = state.get('load_limit', 4 * cpus)
            minimum = state.get('min_idle_pct', 15)
            sample = self.cpu_idle(state, read_only=read_only or essential)
            idle = sample.get('idle_pct')
            previous_idle = sample.get('previous_idle_pct')
            gate = self.gate_status()
            reason, rule = None, None
            if not essential:
                if gate:
                    rule = 'gate'
                    reason = 'release gate in progress (pid %d)' % gate['pid']
                elif load > limit:
                    rule = 'load'
                    reason = 'machine load %.2f (limit %.2f; %d CPUs)' % (load, limit, cpus)
                elif idle is not None and previous_idle is not None and max(idle, previous_idle) < minimum:
                    rule = 'idle'
                    reason = 'machine CPU idle %.1f%% (minimum %.1f%%; two consecutive samples)' % (idle, minimum)
            if reason:
                reason += '; idle %s; load %.2f; rule %s' % (
                    'unavailable' if idle is None else '%.1f%%' % idle, load, rule)
            return {'load': load, 'cpu_count': cpus, 'load_limit': limit, 'gate': gate,
                    'idle_pct': idle, 'previous_idle_pct': previous_idle, 'min_idle_pct': minimum,
                    'idle_sampled_at': sample.get('sampled_at'), 'idle_error': sample.get('error'),
                    'deferred': reason is not None, 'reason': reason, 'rule': rule}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise CapacityError('machine admission unavailable: %s' % exc) from exc

    def maximum(self, state, provider):
        value = state.get('machine_max_per_provider', 0)
        return value.get(provider, 0) if isinstance(value, dict) else value

    def identity_alive(self, identity, table):
        if not isinstance(identity, dict) or type(identity.get('pid')) is not int or identity['pid'] < 1:
            return True
        actual = table.get(identity['pid'])
        if actual is None:
            return False
        start = identity.get('start')
        return not start or ' '.join(str(start).split()) == actual['start']

    def identities(self, job):
        directory = Path(job['job_dir'])
        identities = []
        if job.get('pid'):
            identities.append({'pid': job['pid'], 'start': job.get('start')})
        for filename in ('started.json', 'launched.json', 'provider.json'):
            try:
                record = json.loads((directory / filename).read_text())
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return None
            identities.append(record)
        return identities

    def live(self, job, identities, table):
        if identities is None:
            return True
        if any(self.identity_alive(identity, table) for identity in identities):
            return True
        directory = Path(job['job_dir'])
        pattern = re.compile(re.escape(str(directory)) + r'(?=$|[\s/])')
        if any(pattern.search(process['command']) for process in table.values()):
            return True
        return not identities and 'owner' in job and self.identity_alive(job['owner'], table)

    def reconcile(self, state, jobs=()):
        for job in jobs:
            if job.get('kind') == 'answer':
                if job.get('job_dir'):
                    state['jobs'].pop(str(Path(job['job_dir']).resolve()), None)
                continue
            if job.get('job_dir') and job.get('state') != 'completing':
                key = str(Path(job['job_dir']).resolve())
                entry = state['jobs'].setdefault(key, {'job_dir': key, 'provider': job['provider']})
                if self.supervisor:
                    entry['supervisor'] = self.supervisor
                if job.get('pid'):
                    entry.update(pid=job['pid'], start=job.get('proc_start'))
        identities = {key: self.identities(job) for key, job in state['jobs'].items()}
        table = process_table() if state['jobs'] or state.get('supervisors') else {}
        state['jobs'] = {key: job for key, job in state['jobs'].items() if self.live(job, identities[key], table)}
        for record in state.get('supervisors', {}).values():
            if 'owner' in record and not self.identity_alive(record['owner'], table):
                record['ready'] = {}

    def supervisor_record(self, state):
        if not self.supervisor:
            return None
        return state.setdefault('supervisors', {}).setdefault(self.supervisor, {
            'project': self.project, 'priority': 0 if self.project == 'autopilot' else 100,
            'ready': {}, 'deferrals': {}})

    def publish(self, ready, jobs=()):
        with self.locked() as state:
            self.reconcile(state, jobs)
            record = self.supervisor_record(state)
            if record is None:
                raise CapacityError('supervisor identity is required for readiness')
            identity = process_table().get(os.getpid())
            if not identity:
                raise CapacityError('supervisor has no verified process identity')
            record.update(ready=dict(ready), updated_at=time.time(),
                          owner={'pid': os.getpid(), 'start': identity['start']})

    def supervisor_shares(self, state, provider, effective):
        shares = []
        for key, record in state.get('supervisors', {}).items():
            minimum = record.get('reserved_min_per_provider')
            if minimum is None:
                minimum = (self.maximum(state, provider) + 1) // 2 if record['project'] != 'autopilot' else 0
            elif isinstance(minimum, dict):
                minimum = minimum.get(provider, 0)
            shares.append({'supervisor': key, 'project': record['project'],
                           'priority': record.get('priority', 0 if record['project'] == 'autopilot' else 100),
                           'reserved_min': minimum, 'ready': record.get('ready', {}).get(provider, False),
                           'updated_at': record.get('updated_at'),
                           'active_jobs': sum(job['provider'] == provider and job.get('supervisor') == key
                                              for job in state['jobs'].values()),
                           'deferrals': record.get('deferrals', {}).get(provider, {}).get('count', 0),
                           'last_deferral': record.get('deferrals', {}).get(provider)})
        total = sum(job['provider'] == provider for job in state['jobs'].values())
        for share in shares:
            protected = [other for other in shares if other['priority'] > share['priority'] and other['ready']
                         and other['reserved_min'] > other['active_jobs']]
            held = sum(other['reserved_min'] - other['active_jobs'] for other in protected)
            share['share_limit'] = max(0, effective - total + share['active_jobs'] - held) if effective else None
            share['reservation_reason'] = None
            if effective and total < effective and effective - total <= held:
                share['reservation_reason'] = '%s slots reserved for %s' % (
                    provider, ', '.join('%s (%s)' % (other['project'], other['supervisor']) for other in protected))
        return sorted(shares, key=lambda share: (-share['priority'], share['supervisor']))

    def record_deferral(self, state, provider, view):
        record = self.supervisor_record(state)
        if record is not None and view.get('reservation_reason'):
            previous = record.setdefault('deferrals', {}).get(provider, {})
            record['deferrals'][provider] = {'count': previous.get('count', 0) + 1,
                                             'at': time.time(), 'reason': view['reservation_reason']}

    def defer(self, provider):
        with self.locked() as state:
            self.reconcile(state)
            view = self.view(state, provider)
            self.record_deferral(state, provider, view)
            return view.get('reservation_reason')

    def view(self, state, provider):
        maximum = self.maximum(state, provider)
        adaptive = state['providers'].get(provider, {})
        effective = adaptive.get('effective_limit', 0)
        if maximum:
            effective = min(effective, maximum) if effective else maximum
        reason = 'machine maximum' if maximum else 'unlimited'
        if adaptive.get('effective_limit'):
            reason = 'rate limit backoff' if time.time() < adaptive.get('backoff_until', 0) else 'recovering after rate limit'
        shares = self.supervisor_shares(state, provider, effective)
        own = next((share for share in shares if share['supervisor'] == self.supervisor), {})
        return {'supervisors': shares, 'supervisor_share': own.get('share_limit'),
                'supervisor_active_jobs': own.get('active_jobs', 0), 'reserved_min': own.get('reserved_min', 0),
                'reservation_reason': own.get('reservation_reason'),
                'machine_active_jobs': sum(job['provider'] == provider for job in state['jobs'].values()),
                'machine_max_per_provider': maximum, 'effective_limit': effective, 'capacity_reason': reason,
                'backoff_until': adaptive.get('backoff_until', 0)}

    def snapshot(self, provider, jobs=(), read_only=False):
        if read_only:
            try:
                try:
                    state = json.loads(self.path.read_text())
                except FileNotFoundError:
                    state = {'version': 1, 'jobs': {}, 'providers': {}, 'feedback': {}}
                self.validate(state)
                return self.view(state, provider)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise CapacityError('machine capacity unavailable: %s' % exc) from exc
        with self.locked() as state:
            self.reconcile(state, jobs)
            self.supervisor_record(state)
            return self.view(state, provider)

    def reserve(self, provider, directory, jobs=()):
        key = str(Path(directory).resolve())
        with self.locked() as state:
            self.reconcile(state, jobs)
            self.supervisor_record(state)
            view = self.view(state, provider)
            if key in state['jobs']:
                return True
            if (view['reservation_reason'] or
                    view['effective_limit'] and view['machine_active_jobs'] >= view['effective_limit']):
                self.record_deferral(state, provider, view)
                return False
            table = process_table()
            identity = table.get(os.getpid())
            if not identity:
                raise CapacityError('supervisor has no verified process identity')
            state['jobs'][key] = {'provider': provider, 'job_dir': key, 'supervisor': self.supervisor,
                                  'owner': {'pid': os.getpid(), 'start': identity['start']}}
            adaptive = state['providers'].setdefault(provider, {})
            adaptive['high_water'] = max(adaptive.get('high_water', 1), view['machine_active_jobs'] + 1)
            return True

    def release(self, directory):
        with self.locked() as state:
            state['jobs'].pop(str(Path(directory).resolve()), None)

    def feedback(self, provider, directory, kind, backoff, local_limit=0, jobs=()):
        if kind not in ('ok', 'rate_limit'):
            return
        key = str(Path(directory).resolve())
        with self.locked() as state:
            if key in state['feedback']:
                return
            self.reconcile(state, jobs)
            adaptive = state['providers'].setdefault(provider, {})
            maximum = self.maximum(state, provider)
            recovery = adaptive.get('recovery_limit') or maximum or max(
                adaptive.get('high_water', 1), local_limit, 2,
                self.view(state, provider)['machine_active_jobs'])
            if maximum:
                recovery = min(recovery, maximum)
            current_time = time.time()
            if kind == 'rate_limit' and current_time >= adaptive.get('backoff_until', 0):
                current = self.view(state, provider)['effective_limit'] or max(
                    adaptive.get('high_water', 1), local_limit, 2,
                    self.view(state, provider)['machine_active_jobs'])
                adaptive['recovery_limit'] = recovery
                adaptive['effective_limit'] = max(1, min(current, recovery) // 2)
                adaptive['backoff_until'] = current_time + backoff
            elif kind == 'ok' and adaptive.get('effective_limit') and current_time >= adaptive.get('backoff_until', 0):
                adaptive['effective_limit'] += 1
                if adaptive['effective_limit'] >= recovery:
                    adaptive.pop('effective_limit')
                    adaptive.pop('backoff_until', None)
                    adaptive.pop('recovery_limit', None)
            state['feedback'][key] = kind
