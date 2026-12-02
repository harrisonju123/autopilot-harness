from __future__ import annotations

import json
import math
import statistics


DEFAULT_UI_PATHS = ('apps/web/', 'apps/ios/', 'src/ui/', 'ui/')


def array(value):
    value = json.loads(value) if isinstance(value, str) else value
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError('expected an array of strings')
    return value


def milestones(config):
    values = config.get('milestones', [])
    if not isinstance(values, list):
        raise ValueError('milestones must be an array of name/tasks objects')
    names = set()
    for value in values:
        if not isinstance(value, dict) or set(value) != {'name', 'tasks'}:
            raise ValueError('each milestone needs name and tasks')
        name = value['name']
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError('milestone names must be nonempty and unique')
        if not isinstance(value['tasks'], list) or not array(value['tasks']) or any(not t for t in value['tasks']):
            raise ValueError('milestone tasks must be a nonempty array of task IDs')
        names.add(name)
    return values


def ui_paths(config):
    paths = config.get('eta_ui_paths', (config.get('bundle') or {}).get('playtest_paths', DEFAULT_UI_PATHS))
    return array(list(paths) if isinstance(paths, tuple) else paths)


def category(task, paths):
    return 'ui' if any(p == root.rstrip('/') or p.startswith(root.rstrip('/') + '/')
                       for p in array(task.get('owned_paths')) for root in paths) else 'non-ui'


def starts_by_task(jobs):
    starts = {}
    for job in jobs:
        start = job.get('started_at')
        if job.get('kind') == 'build' and isinstance(start, (int, float)) and math.isfinite(start):
            tid = job['task_id']
            starts[tid] = min(starts.get(tid, start), start)
    return starts


def percentiles(values):
    ordered = sorted(values)
    position = (len(ordered) - 1) * .75
    low = int(position)
    high = math.ceil(position)
    return {'median': statistics.median(ordered),
            'p75': ordered[low] + (ordered[high] - ordered[low]) * (position - low),
            'samples': len(ordered)}


def cycle_times(tasks, jobs, paths):
    starts = starts_by_task(jobs)
    samples = {}
    for task in tasks:
        start = starts.get(task['id'])
        end = task.get('updated_at')
        if task['state'] != 'done' or start is None or not isinstance(end, (int, float)):
            continue
        elapsed = end - start
        if not math.isfinite(elapsed) or elapsed <= 0:
            continue
        key = (task['provider'], category(task, paths))
        samples.setdefault(key, []).append(elapsed)
    return {key: percentiles(values) for key, values in samples.items()}


def estimate_milestones(config, tasks, jobs, now, waiting=()):
    definitions = milestones(config)
    paths = ui_paths(config)
    stats = cycle_times(tasks, jobs, paths)
    by_id = {task['id']: task for task in tasks}
    starts = starts_by_task(jobs)
    results = []
    for definition in definitions:
        memo, visiting, steps, reasons = {}, set(), [], []

        def visit(tid):
            if tid in visiting:
                reasons.append('dependency cycle at ' + tid)
                return 0, 0, []
            if tid in memo:
                return memo[tid]
            task = by_id.get(tid)
            if task is None:
                reasons.append('unknown task ' + tid)
                return 0, 0, []
            if task['state'] == 'done':
                memo[tid] = (0, 0, [])
                return memo[tid]
            visiting.add(tid)
            replaced = task['state'] == 'superseded'
            dependencies = array(task.get('superseded_by') if replaced else task.get('depends_on'))
            if replaced and not dependencies:
                reasons.append(tid + ' has no completed replacements')
            ancestors = [visit(dependency) for dependency in dependencies]
            visiting.remove(tid)
            median = max((a[0] for a in ancestors), default=0)
            upper = max((a[1] for a in ancestors), default=0)
            path = max(ancestors, key=lambda a: a[1])[2] if ancestors else []
            if not replaced:
                steps.append({'id': tid, 'title': task.get('title'), 'state': task['state']})
                if task['state'] == 'blocked' or task.get('hold_reason'):
                    reasons.append(tid + ': ' + (task.get('hold_reason') or task.get('question') or 'blocked'))
                sample = stats.get((task['provider'], category(task, paths)))
                if sample is None:
                    reasons.append('no measured %s %s cycles for %s' % (task['provider'], category(task, paths), tid))
                else:
                    elapsed = max(0, now - starts[tid]) if tid in starts else 0
                    if elapsed >= sample['p75']:
                        reasons.append(tid + ' has exhausted its measured p75 cycle time')
                    delay = max(0, (task.get('cooldown_until') or 0) - now)
                    median += max(60, sample['median'] - elapsed) + delay
                    upper += max(60, sample['p75'] - elapsed) + delay
                path = path + [tid]
            memo[tid] = median, upper, path
            return memo[tid]

        roots = [visit(tid) for tid in definition['tasks']]
        low = max((root[0] for root in roots), default=0)
        high = max((root[1] for root in roots), default=0)
        complete = not steps and not reasons
        if not complete:
            reasons.extend(waiting)
        reasons = list(dict.fromkeys(reasons))
        results.append({'name': definition['name'], 'tasks': definition['tasks'], 'complete': complete,
                        'remaining_steps': steps, 'critical_path': max(roots, key=lambda r: r[1])[2],
                        'seconds': [low, high] if not reasons else None,
                        'eta': [now + low, now + high] if not reasons else None,
                        'reasons': reasons,
                        'cycle_times': [{'provider': provider, 'category': kind, **sample}
                                        for (provider, kind), sample in sorted(stats.items())]})
    return results


def slipped(previous, current):
    if not previous or current.get('complete') or not current.get('eta'):
        return False
    baseline = previous.get('eta_upper')
    at = previous.get('at')
    return (isinstance(baseline, (int, float)) and isinstance(at, (int, float)) and baseline > at
            and current['eta'][1] - at > 1.5 * (baseline - at))
