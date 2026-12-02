class SchedulingMixin:
    def ready_work(self, provider, t, read_only=False):
        previous = self._capacity_read_only
        self._capacity_read_only = previous or read_only
        try:
            return [x['id'] for x, _ in self.dispatch_queue(provider, t)]
        finally:
            self._capacity_read_only = previous

    def playtest_feedback_text(self):
        t = now()
        if self._feedback_cache and self._feedback_cache[0] > t:
            return self._feedback_cache[1]
        path = (self.cfg.raw.get('bundle') or {}).get('feedback_file', 'docs/FEEDBACK.md')
        try:
            rc, text, _ = run_cmd([self.cfg.git, '-C', str(self.cfg.repo), 'show',
                                   '%s/%s:%s' % (self.cfg.remote, self.cfg.base_branch, path)],
                                  cwd=str(self.state_dir), env=tool_env(), timeout=60)
        except (OSError, ValueError):
            rc, text = 1, ''
        text = text if rc == 0 and isinstance(text, str) else ''
        self._feedback_cache = (t + FEEDBACK_CACHE_SECONDS, text)
        return text

    def schedule(self, tasks=None):
        tasks = self.tasks() if tasks is None else tasks
        by_id = {x['id']: x for x in tasks if isinstance(x['id'], str)}
        open_ids = [tid for tid, x in by_id.items() if x['state'] not in ('done', 'superseded')]
        open_set = set(open_ids)

        def sources(dep, seen):
            source = by_id.get(dep) if isinstance(dep, str) else None
            if not source or dep in seen:
                return set()
            if source['state'] == 'superseded':
                found = set()
                for replacement in source.get('superseded_by') or []:
                    found |= sources(replacement, seen | {dep})
                return found
            return {dep} if dep in open_set else set()

        dependents = {tid: set() for tid in open_ids}
        pending = {tid: set() for tid in open_ids}
        for tid in open_ids:
            for dep in by_id[tid].get('depends_on') or []:
                for source in sources(dep, set()) - {tid}:
                    dependents[source].add(tid)
                    pending[tid].add(source)
        order, frontier = [], [tid for tid in open_ids if not pending[tid]]
        remaining = {tid: len(pending[tid]) for tid in open_ids}
        while frontier:
            tid = frontier.pop()
            order.append(tid)
            for child in dependents[tid]:
                remaining[child] -= 1
                if not remaining[child]:
                    frontier.append(child)
        reach, depth = {}, {}
        for tid in open_ids:
            reach[tid], depth[tid] = set(dependents[tid]), 1
        for tid in reversed(order):
            for child in dependents[tid]:
                reach[tid] |= reach[child]
                depth[tid] = max(depth[tid], depth[child] + 1)
        gates = set()
        for gate in playtest_gate_ids(self.playtest_feedback_text(), by_id):
            gates |= sources(gate, set())
        started = {r[0] for r in self.db.execute('SELECT DISTINCT task_id FROM jobs')}
        scores = {}
        for tid in open_ids:
            task = by_id[tid]
            priority = task.get('priority')
            priority = priority if type(priority) is int else 0
            playtest = bool(({tid} | reach[tid]) & gates)
            in_flight = task['state'] != 'queued' or tid in started or any(task.get(k) for k in IN_FLIGHT_FIELDS)
            score = (SCORE_WEIGHTS['priority'] * priority + SCORE_WEIGHTS['playtest'] * playtest
                     + SCORE_WEIGHTS['in_flight'] * in_flight + SCORE_WEIGHTS['dependent'] * len(reach[tid]))
            scores[tid] = {'score': score, 'dependents': len(reach[tid]), 'playtest': playtest,
                           'in_flight': in_flight, 'priority': priority}

        def rank(tid):
            return (depth[tid], scores[tid]['score'], -(by_id[tid]['ord'] or 0))
        path = []
        step = max(open_ids, key=rank, default=None)
        while step is not None:
            path.append(step)
            step = max((c for c in dependents[step] if depth[c] == depth[step] - 1 and c not in path),
                       key=rank, default=None)
        return {'scores': scores, 'critical_path': path}

    def dispatch_tier(self, task):
        return 0

    def dispatch_queue(self, provider, t, scores=None):
        scores = self.schedule()['scores'] if scores is None else scores
        work = [(x, 'review') for x in self.tasks("state='review_pending' AND hold_reason IS NULL")
                if not self.active_check(x['id']) and not self.main_sync_pending(x)
                and self.reviewer_for(x) == provider and (x['cooldown_until'] or 0) <= t]
        work += [(x, 'build') for x in self.build_candidates(provider)
                 if (x['cooldown_until'] or 0) <= t and self.deps_done(x)]
        changed = self.inflight_changed_files()

        def key(item):
            task, kind = item
            overlap = kind == 'build' and any(path_matches(p, likely) for tid, paths in changed.items()
                        if tid != task['id'] for p in paths for likely in task['owned_paths'])
            return (self.dispatch_tier(task), overlap, kind == 'build' and task['provider'] != provider,
                    -scores.get(task['id'], {}).get('score', 0), kind != 'review', task['ord'] or 0, str(task['id']))
        return sorted(work, key=key)

    def inflight_changed_files(self):
        changed = {}
        for task in self.tasks("state NOT IN ('done','superseded') AND build_worktree IS NOT NULL AND base_sha IS NOT NULL"):
            try:
                intent = json.loads(self.setting('build_refresh:' + task['id']) or 'null')
                changed[task['id']] = intent['changed'] if intent and intent.get('continuous') else self.changed_paths(
                    task['build_worktree'], task['base_sha'])
            except (SupervisorError, OSError, ValueError, KeyError, AttributeError, TypeError):
                changed[task['id']] = []
        return changed

    def ready_scores(self, tasks=None):
        t = now()
        schedule = self.schedule(tasks)
        ready = {}
        previous = self._capacity_read_only
        self._capacity_read_only = True
        try:
            for provider in self.cfg.providers:
                for task, kind in self.dispatch_queue(provider, t, schedule['scores']):
                    entry = ready.setdefault(task['id'], dict(
                        {'score': 0, 'dependents': 0, 'playtest': False, 'in_flight': False, 'priority': 0},
                        **schedule['scores'].get(task['id'], {}), task=task['id'], kind=kind, providers=[],
                        ord=task['ord'] or 0, tier=self.dispatch_tier(task)))
                    entry['providers'].append(provider)
        finally:
            self._capacity_read_only = previous
        ranked = sorted(ready.values(), key=lambda x: (x['tier'], -x.get('score', 0), x['kind'] != 'review', x['ord'], x['task']))
        return {'critical_path': schedule['critical_path'], 'ready': ranked}

    def health_findings(self):
        t = now()
        found = {}
        available, ready_tasks = [], set()
        if not self.paused() and not self.setting('toolchain_question') and not self.machine_admission()['deferred']:
            for provider in self.cfg.providers:
                ready_tasks.update(self.ready_work(provider, t))
                prow = self.provider_row(provider)
                if not self.provider_has_capacity(provider) or prow['auth_blocked'] or (prow['cooldown_until'] or 0) > t:
                    continue
                available.append(provider)
                ready = self.ready_work(provider, t)
                last = self.db.execute('SELECT MAX(COALESCE(started_at, created_at)) FROM jobs WHERE provider=?',
                                       (provider,)).fetchone()[0] or 0
                if ready:
                    last = max(last, min(max(self.task(tid)['updated_at'] or t,
                                             self.task(tid)['cooldown_until'] or 0) for tid in ready))
                if ready and t - last > self.cfg.idle_alert:
                    found['idle:' + provider] = '%s has started no job for %d min while %s are ready and capacity is available' % (
                        provider, (t - last) // 60, ', '.join(ready[:5]))
        if ready_tasks and available:
            since = self.setting('idle_capacity_since')
            if since is None:
                self.db.execute('INSERT INTO settings(key,value) VALUES (?,?)', ('idle_capacity_since', str(t)))
            elif t - float(since) > self.cfg.idle_alert:
                found['idle_capacity'] = 'idle capacity for %d min: ready work %s; free provider slots: %s' % (
                    (t - float(since)) // 60, ', '.join(sorted(ready_tasks)[:5]), ', '.join(available))
        else:
            self.db.execute('DELETE FROM settings WHERE key=?', ('idle_capacity_since',))
        self._commit()
        if self.cfg.main_behind_alert:
            order = self.merge_order()
            deferred = {task['id'] for task in order if self.main_sync_deferred(task, order)}
            for tree in self.tree_distances():
                if (tree['task'] not in deferred and tree['behind_main'] is not None
                        and tree['behind_main'] >= self.cfg.main_behind_alert):
                    found['behind:' + tree['task']] = '%s tree is %d commits behind main (alert at %d)' % (
                        tree['task'], tree['behind_main'], self.cfg.main_behind_alert)
        for x in self.tasks("state IN ('approved','integrating') AND hold_reason IS NULL"):
            if t - (x['approved_at'] or x['updated_at'] or t) > max(self.cfg.approved_alert, self.cfg.integration_hold):
                found['approved:' + x['id']] = '%s has been approved for %d min without merging' % (
                    x['id'], (t - (x['approved_at'] or x['updated_at'])) // 60)
        for x in self.tasks("state IN ('queued','building','review_pending','reviewing') AND hold_reason IS NULL"):
            last_build = (x['attempt'] or 0) >= self.cfg.max_attempts - 1
            last_review = (x['review_attempt'] or 0) >= self.cfg.max_attempts - 1
            if last_build or last_review:
                found['limit:%s:%s:%s' % (x['id'], x['attempt'], x['review_attempt'])] = (
                    '%s is on its last %s attempt (%s/%s builds, %s/%s reviews)' % (
                        x['id'], 'build' if last_build else 'review', x['attempt'], self.cfg.max_attempts,
                        x['review_attempt'], self.cfg.max_attempts))
        patterns = {'invalid_reviews': 'failure invalid_review', 'timeouts': 'timed out; requeued',
                    'capacity': 'rate/usage limited', 'tick_errors': 'tick error',
                    'rereviews': 'approval NOT reused'}
        for code, pattern in patterns.items():
            n = self.db.execute("SELECT COUNT(*) FROM events e LEFT JOIN tasks t ON t.id=e.task_id "
                                "WHERE e.at>=? AND e.message LIKE ? AND (t.state IS NULL OR t.state!='superseded')",
                                (t - 86400, '%' + pattern + '%')).fetchone()[0]
            if n >= self.cfg.incident_alert:
                found['repeated:' + code] = '%d %s in the last 24h' % (n, code.replace('_', ' '))
        try:
            trees = sum(1 for c in self.cfg.worktree_root.iterdir() if c.is_dir())
        except OSError:
            trees = 0
        if trees > self.cfg.worktree_alert:
            reasons = self.guard_retention_reasons()
            found['worktrees'] = '%d worktrees under %s (alert above %d)%s' % (
                trees, self.cfg.worktree_root, self.cfg.worktree_alert,
                '; top retention reasons: ' + ', '.join('%s %d' % kv for kv in reasons) if reasons else '')
        for job in self.live_jobs():
            stall = self.stalled(job, self.cfg.stall_alert, t)
            if stall:
                found['stall:%d' % job['id']] = 'job %d (%s %s by %s) has shown no provider activity for %d min; evidence: %s' % (
                    job['id'], job['task_id'], job['kind'], job['provider'], stall['age_seconds'] // 60, stall['evidence'])
        free = shutil.disk_usage(str(self.state_dir)).free / 1e9
        if free < self.cfg.min_free_gb:
            found['disk'] = 'only %.1f GB free disk (alert below %.0f GB)' % (free, self.cfg.min_free_gb)
        try:
            directories = stale_tmp_directories(t)
            total = sum(size for _, size in directories)
            if total > self.cfg.tmp_alert_gb * 1e9:
                found['tmp'] = '%s holds %d bytes (%.3f GB) in user-owned directories older than 2 hours (alert above %.3f GB); largest: %s' % (
                    TMP_ALERT_ROOT, total, total / 1e9, self.cfg.tmp_alert_gb,
                    ', '.join('%s: %d bytes' % item for item in directories[:5]))
        except OSError as e:
            found['tmp_size'] = '%s size unavailable: %s' % (TMP_ALERT_ROOT, e)
            previous = self.health_alerts().get('tmp')
            if previous:
                found['tmp'] = previous
        data = self.cfg.private_data
        if data:
            try:
                target = Path(data['path'])
                if target.resolve() != target or not target.is_dir():
                    raise SupervisorError('private_data.path is missing or changed: %s' % target)
                total = private_data_size(target)
                budget = data.get('budget_gb', 5)
                if total > budget * 1e9:
                    largest = sorted(((p.name, private_data_size(p)) for p in target.iterdir()
                                      if not p.is_symlink() and p.is_dir()), key=lambda item: (-item[1], item[0]))[:5]
                    found['private_data_budget'] = 'private_data uses %d bytes (%.3f GB); budget %.3f GB; largest top-level directories: %s' % (
                        total, total / 1e9, budget, ', '.join('%s: %d bytes' % item for item in largest) or 'none (top-level files)')
            except (OSError, SupervisorError) as e:
                found['private_data_size'] = 'private_data size unavailable: %s' % e
                previous = self.health_alerts().get('private_data_budget')
                if previous:
                    found['private_data_budget'] = previous
        return found

    def health_alerts(self):
        return {r[0][len('health:'):]: r[1] for r in
                self.db.execute("SELECT key, value FROM settings WHERE key LIKE 'health:%'").fetchall()}

    def health_tick(self):
        t = now()
        if t < self._health_next:
            return
        self._health_next = t + self.cfg.health_interval
        found = self.health_findings()
        current = self.health_alerts()
        for code, message in found.items():
            if code not in current:
                self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)', ('health:' + code, message))
                self.event(None, supervisor_event('health', message))
            elif current[code] != message:
                self.db.execute('UPDATE settings SET value=? WHERE key=?', (message, 'health:' + code))
        for code, message in current.items():
            if code not in found:
                self.db.execute('DELETE FROM settings WHERE key=?', ('health:' + code,))
                self.event(None, 'health resolved: ' + message)
        self.db.commit()
        self.maybe_digest()

    def maybe_digest(self):
        today = time.strftime('%Y-%m-%d')
        if self.setting('digest_date') == today or time.localtime().tm_hour < self.cfg.digest_hour:
            return
        journal.queue_daily(self, today)
        self.write_digest()
        self.set_setting('digest_date', today)

    def write_digest(self):
        path, summary = self.build_digest()
        self.event(None, supervisor_event('digest', '%s; %s' % (summary, path)))
        return path

    def pending_playtests(self):
        bundle = self.cfg.raw.get('bundle') or {}
        tasks = {task['id']: task for task in self.tasks()}
        feedback = {}
        pending = []
        for path in (self.state_dir / 'releases').glob('*/build.json'):
            build = read_json(path)
            if not isinstance(build, dict):
                continue
            sha = build.get('candidate_sha', '')
            if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or path.parent.name != sha:
                continue
            task = tasks.get(build.get('task'), {})
            eligible = any(p.startswith(tuple(bundle.get('playtest_paths', []))) for p in task.get('owned_paths', []))
            if not build.get('playtest', eligible):
                continue
            feedback_file = build.get('feedback_file', bundle.get('feedback_file', 'docs/FEEDBACK.md'))
            if feedback_file not in feedback:
                rc, text, _ = self.git(self.cfg.repo, 'show', '%s/%s:%s' %
                                       (self.cfg.remote, self.cfg.base_branch, feedback_file), check=False)
                feedback[feedback_file] = re.findall(r'(?<![0-9A-Za-z])[0-9a-fA-F]{7,40}(?![0-9A-Za-z])', text) if rc == 0 else []
            if any(sha.startswith(prefix.lower()) for prefix in feedback[feedback_file]):
                continue
            build['feedback_file'] = feedback_file
            exported_at = build.get('exported_at')
            if not isinstance(exported_at, (int, float)):
                exported_at = path.stat().st_mtime
            pending.append((exported_at, sha, build, path.parent))
        return [(build, path) for _, _, build, path in sorted(pending, key=lambda item: (item[0], item[1]), reverse=True)]

    def build_digest(self, window=86400):
        def capped(items, limit, label):
            return items[:limit] + (['- ... %d more %s' % (len(items) - limit, label)] if len(items) > limit else [])
        t = now()
        since = t - window
        events = [dict(r) for r in self.db.execute('SELECT at, task_id, message FROM events WHERE at>=? ORDER BY id', (since,))]

        def count(pattern):
            return sum(1 for e in events if pattern in e['message'])
        tasks = self.tasks()
        states = {}
        for x in tasks:
            states[x['state']] = states.get(x['state'], 0) + 1
        done = [x for x in tasks if x['state'] == 'done' and (x['updated_at'] or 0) >= since]
        status = self.status_data()
        questions = status['questions']
        alerts = self.health_alerts()
        beat = read_json(self.state_dir / 'heartbeat-check.json') or {}
        build = read_json(self.state_dir / 'latest-build.json')
        playtests = self.pending_playtests()

        lines = ['# Autopilot digest %s' % time.strftime('%Y-%m-%d %H:%M'),
                 'Window: %s to %s' % (iso(since), iso(t)), '', '## Needs you']
        needs = ['- %s: %s' % (q.get('task') or q.get('provider'), redact(q['question'])[:800]) for q in questions
                 if q.get('task') != 'health']
        needs += ['- PLAYTEST %s: %s' % (build.get('task'), parse_supervisor_message(playtest_message(build, path))['body'])
                  for build, path in playtests]
        needs += capped(['- HUMAN CHECK %s; approved at %s, not yet in a playtest export'
                         % (redact(human_check_label(r['task'], item))[:600], r['sha'])
                         for r in self.pending_human_checks() for item in r['items']], 10, 'human checks')
        needs += ['- %s %s (worker question auto-answered; apply it to the protected config if you agree)'
                  % (e['task_id'], redact(e['message'])[:800]) for e in events if e['message'].startswith('CONFIG REQUEST:')]
        if beat.get('alert'):
            needs.append('- heartbeat: %s' % beat['alert'])
        lines += needs or ['- nothing']

        lines += ['', '## Blocks by class']
        lines += ['- %s %s (%.1f h old; %.1f h without progress): %s' % (
            row['class'], row['task'], row['age_seconds'] / 3600, row['no_progress_seconds'] / 3600, row['strategy'])
            for row in status['blocks']] or ['- none']

        lines += ['', '## Progress',
                  '- Tasks: %d of %d done (%s)' % (states.get('done', 0), len(tasks),
                                                   ', '.join('%s %d' % kv for kv in sorted(states.items())))]
        for x in status['superseded']:
            lines.append('- Superseded %s by %s: %s' % (x['id'], ', '.join(x['superseded_by']), x['question']))
        for x in status['held']:
            lines.append('- Held %s: %s' % (x['id'], x['hold_reason']))
        for x in done:
            first = self.db.execute('SELECT MIN(created_at) FROM jobs WHERE task_id=?', (x['id'],)).fetchone()[0]
            cycle = ' in %.1f h' % ((x['updated_at'] - first) / 3600) if first else ''
            jobs = self.db.execute('SELECT COUNT(*) FROM jobs WHERE task_id=?', (x['id'],)).fetchone()[0]
            lines.append('- Completed %s: %s (%s; %d jobs%s)' % (x['id'], x['title'], x['pr_url'] or 'no PR', jobs, cycle))
        rc, log, _ = run_cmd([self.cfg.git, '-C', str(self.cfg.repo), 'log', '--first-parent', '--format=%h %s',
                              '--since=@%d' % int(since), '%s/%s' % (self.cfg.remote, self.cfg.base_branch)],
                             env=tool_env(), timeout=60)
        commits = [c for c in log.splitlines() if c.strip()] if rc == 0 else []
        lines.append('- Main commits: %d' % len(commits))
        lines += ['  - %s' % c[:160] for c in commits[:25]]
        if build:
            lines.append('- Latest checked browser build: %s at %s' % (str(build.get('sha'))[:12], build.get('path')))

        lines += ['', '## In flight and next']
        planner = status.get('planner')
        if planner:
            lines.append('- Planner: %s — %s' % (planner['state'], planner['reason']))
        live = self.live_jobs()
        lines += ['- Running: %s %s by %s for %d min, last activity %d min ago' % (
                      j['task_id'], j['kind'], j['provider'], (t - (j['started_at'] or t)) // 60,
                      self.job_activity(j, t)['age_seconds'] // 60)
                  for j in live] or ['- Running: nothing']
        lines += ['- Checking: %s %s for %d min' % (c['task_id'], c['kind'], c['age_seconds'] // 60)
                  for c in status['check_jobs']]
        if status['integration_lease']:
            lines.append('- ' + self.integration_lease_text(status['integration_lease']))
        for provider in self.cfg.providers:
            prow = self.provider_row(provider)
            note = ' (auth blocked)' if prow['auth_blocked'] else (
                ' (cooldown until %s)' % iso(prow['cooldown_until']) if (prow['cooldown_until'] or 0) > t else '')
            lines.append('- Ready for %s%s: %s' % (provider, note, ', '.join(self.ready_work(provider, t, read_only=True)) or 'none'))
        waiting = [x['id'] for x in tasks if x['state'] == 'queued' and not self.deps_done(x)]
        lines.append('- Waiting on dependencies: %s' % (', '.join(waiting) or 'none'))

        lines += ['', '## Quality',
                  '- Approvals %d, revision requests %d, approvals carried %d, re-reviews after main moved %d, invalid reviews %d'
                  % (count('approved exact SHA'), count('requested revisions'), count('carried to'),
                     count('approval NOT reused'), count('failure invalid_review'))]
        revisions = []
        for j in self.db.execute("SELECT task_id, outcome FROM jobs WHERE kind='review' AND finished_at>=?", (since,)):
            res = (json.loads(j['outcome'] or '{}').get('result') or {})
            if res.get('verdict') == 'revise':
                revisions += ['- Revision %s [%s] %s' % (j['task_id'], f.get('severity'), redact(f.get('detail', ''))[:300])
                              for f in (res.get('findings') or [])[:3]]
        lines += capped(revisions, 20, 'revision findings')
        for task in tasks:
            history = task.get('review_history') or []
            if history:
                lines.append('- Convergence %s: %s; state %s' % (task['id'], '; '.join(
                    'round %d %s: %d new, %d unresolved, %d total' %
                    (i, r['verdict'], r['new'], r['unresolved'], r['total'])
                    for i, r in enumerate(history, 1)), task['state']))
        lines += ['- Dispute awaiting operator %s %s [%s]: upheld %s times; criterion %s' % (
            x['task'], x['finding'], x['severity'], x['upheld'], redact(x['criterion'])[:200])
            for x in status['disputes']] or ['- Disputes awaiting operator: none']
        lines.append('- Dispute rulings: %d withdrawn, %d upheld' % (count('withdrawn by reviewer:'), count('upheld by reviewer:')))
        lines += ['- Repair size %s: %s' % (e['task_id'], e['message'][len('REPAIR SIZE: '):])
                  for e in events if e['message'].startswith('REPAIR SIZE:')] or ['- Repair size events: none']
        escalations = [e for e in status['escalations'] if e['outcome'] == 'pending' or (e['at'] or 0) >= since
                       or (e['outcome_at'] or 0) >= since]
        lines += ['- Escalation %s: %s -> %s after %s rejected builds at %s; outcome %s'
                  % (e['task'], e['from'], e['to'], e['after'], iso(e['at']), e['outcome']) for e in escalations] \
            or ['- Escalations: none']
        kinds = {}
        for e in events:
            m = re.match(r'failure (\w+):', e['message'])
            if m:
                kinds.setdefault(m.group(1), set()).add(e['task_id'] or '-')
        lines += ['- Failures %s: %s' % (k, ', '.join(sorted(v))) for k, v in sorted(kinds.items())] or ['- Failures: none']
        lines += ['- Auto-answered %s: %s' % (e['task_id'], redact(e['message'])[:600]) for e in events
                  if parse_supervisor_message(e['message'])['event'] == 'auto_answered'] or ['- Auto-answered worker questions: none']
        conflicts, hotspots = {}, {}
        for e in events:
            m = CONFLICT_EVENT_RE.match(e['message'])
            if not m:
                continue
            try:
                files = [str(f) for f in json.loads(m.group(3))]
            except ValueError:
                files = []
            entry = conflicts.setdefault(e['task_id'] or '-', {'rounds': 0, 'files': {}})
            entry['rounds'] += 1
            for f in files:
                entry['files'][f] = entry['files'].get(f, 0) + 1
                hotspots[f] = hotspots.get(f, 0) + 1
        lines += ['- Main conflicts %s: %d rounds; %s' % (tid, c['rounds'], ', '.join(
            '%s x%d' % kv if kv[1] > 1 else kv[0] for kv in sorted(c['files'].items())) or 'files not recorded')
            for tid, c in sorted(conflicts.items())] or ['- Main conflicts: none']
        repeated = sorted((kv for kv in hotspots.items() if kv[1] > 1), key=lambda kv: (-kv[1], kv[0]))
        if repeated:
            lines.append('- Conflict hotspots: %s' % ', '.join('%s x%d' % kv for kv in repeated[:20]))
        new_lessons = self.db.execute('SELECT task_id, text FROM lessons WHERE at>=? ORDER BY id', (since,)).fetchall()
        lines += capped(['- New lesson (%s): %s' % (r['task_id'], r['text']) for r in new_lessons], 20, 'lessons; run `lessons`')
        new_followups = self.db.execute('SELECT task_id, severity, detail FROM followups WHERE at>=? ORDER BY id', (since,)).fetchall()
        lines += capped(['- New follow-up (%s, %s): %s' % (r['task_id'], r['severity'], r['detail'][:300]) for r in new_followups],
                        20, 'follow-ups; run `followups`')
        lines.append('- Open follow-ups total: %d' % len(self.open_followups(10000)))

        lines += ['', '## Capacity and uptime']
        admission = status['machine_admission']
        deferrals = count('deferred: machine load') + count('deferred: machine CPU idle') + count('deferred: release gate')
        lines.append('- %s; %d machine deferral episodes in this window' % (self.machine_load_text(admission), deferrals))
        for provider in self.cfg.providers:
            shared = self.provider_capacity(provider, read_only=True)
            lines.append('- %s machine capacity: %d active; effective limit %s; %s' % (
                provider, shared['machine_active_jobs'],
                'unavailable' if shared.get('capacity_error') else shared['effective_limit'] or 'unlimited',
                shared['capacity_reason']))
            lines += ['- %s %s' % (provider, line) for line in self.capacity_share_lines(shared)]
            busy = 0.0
            for j in self.db.execute('SELECT started_at, finished_at FROM jobs WHERE provider=? AND started_at IS NOT NULL '
                                     'AND COALESCE(finished_at, ?) >= ?', (provider, t, since)):
                busy += max(0.0, min(j['finished_at'] or t, t) - max(j['started_at'], since))
            lines.append('- %s session-hours %.1f over %.1f elapsed hours' % (provider, busy / 3600, window / 3600))
        checked = [dict(r) for r in self.db.execute(
            "SELECT started_at, finished_at, state, dispatch_ticks FROM checks WHERE started_at IS NOT NULL "
            "AND COALESCE(finished_at, ?) >= ?", (t, since))]
        check_seconds = sum(max(0.0, min(c['finished_at'] or t, t) - max(c['started_at'], since)) for c in checked)
        ended = [c for c in checked if c['state'] != 'running']
        overlapped = sum(1 for c in ended if c['dispatch_ticks'])
        lines.append('- Supervisor checks: %d finished, %d running, %.1f min total check time; %d of %d (%s) ran while '
                     'the loop kept dispatching' % (len(ended), len(checked) - len(ended), check_seconds / 60, overlapped,
                                                    len(ended), '%d%%' % round(100 * overlapped / len(ended)) if ended else 'n/a'))
        reuse = self.check_reuse_stats()
        lines.append('- Checks in 24h: %d runs, %d reuses, %.1f estimated minutes saved' %
                     (reuse['runs'], reuse['reuses'], reuse['estimated_minutes_saved']))
        game_checks = {'fast': [0, 0.0], 'full': [0, 0.0]}
        for row in self.db.execute('SELECT outcome FROM checks WHERE finished_at>=? AND reused_from IS NULL', (since,)):
            for item in json.loads(row['outcome'] or '{}').get('evidence') or []:
                mode = item.get('check_mode')
                if mode in game_checks:
                    game_checks[mode][0] += 1
                    game_checks[mode][1] += item.get('seconds', 0)
        lines.append('- Game checks: fast %d (%.1f min), full %d (%.1f min)' % (
            game_checks['fast'][0], game_checks['fast'][1] / 60,
            game_checks['full'][0], game_checks['full'][1] / 60))
        asleep = sum(int(m.group(1)) for e in events if (m := re.search(r'Mac was asleep for (\d+) min', e['message'])))
        down = sum(int(m.group(1)) for e in events if (m := re.search(r'supervisor was not running for (\d+) min', e['message'])))
        lines.append('- Mac asleep %d min; supervisor down %d min' % (asleep, down))
        lines.append('- Capacity cooldowns %d, timeouts %d, tick errors %d'
                     % (count('rate/usage limited'), count('timed out; requeued'), count('tick error')))
        try:
            trees = sum(1 for c in self.cfg.worktree_root.iterdir() if c.is_dir())
        except OSError:
            trees = 0
        lines.append('- Worktrees %d; free disk %.1f GB' % (trees, shutil.disk_usage(str(self.state_dir)).free / 1e9))

        lines += ['', '## Flaky checks']
        lines += ['- %s: %d occurrences (%d in 24h); %s' % (e['test'], e['count'], len(e['recent']),
                  json.dumps(e['evidence'])) for e in self.check_ledger('flaky:')] or ['- none']
        lines += ['', '## Broken checks']
        lines += ['- MAIN BROKEN: %s %s' % (' '.join(e['command']), e['signature'])
                  for e in self.check_ledger('broken_check:') if e['active']] or ['- none']
        lines += ['', '## Health alerts'] + (['- %s' % m for m in alerts.values()] or ['- none'])

        start, end = local_day_start(t, 1), local_day_start(t)
        yesterday = intervention_rows(self.db, start, end)
        causes = {}
        for r in yesterday:
            causes[r['cause']] = causes.get(r['cause'], 0) + 1
        lines += ['', '## Operator interventions yesterday (%s)' % time.strftime('%Y-%m-%d', time.localtime(start))]
        if yesterday:
            lines.append('- %d total: %s' % (len(yesterday), ', '.join(
                '%s %d' % kv for kv in sorted(causes.items(), key=lambda kv: (-kv[1], kv[0])))))
            lines += capped(['- %s %s %s [%s]: %s' % (time.strftime('%H:%M', time.localtime(r['at'])), r['command'],
                                                      r['task_id'] or '-', r['cause'], clip(r['reason'], 300).replace('\n', ' '))
                             for r in yesterday], 40, 'interventions')
        else:
            lines.append('- none')
        folder = self.state_dir / 'digests'
        folder.mkdir(exist_ok=True)
        path = folder / ('digest-%s.md' % time.strftime('%Y-%m-%d'))
        path.write_text(redact('\n'.join(lines) + '\n'))
        summary = '%d needs-you, %d done, %d approvals, %d revision requests, %d alerts' % (
            len(needs), len(done), count('approved exact SHA'), count('requested revisions'), len(alerts))
        summary += ', %d machine deferrals (%s)' % (deferrals, self.machine_load_text(admission).replace(';', ' /'))
        return path, summary

    def write_heartbeat(self):
        write_json(self.state_dir / 'heartbeat.json', {'pid': os.getpid(), 'at': now(), 'paused': self.paused()})

    def tick(self):
        self.reload_environment()
        self.reload_tasks()
        self.reconcile_checks()
        self.observe_activity()
        self.reconcile_jobs()
        self.sweep_private_tasks()
        journal.apply_completed(self)
        if self.setting('machine_deferred'):
            self.machine_admission(record=True)
        environment_ok = self.environment_ready()
        tools_ok = self.toolchain_ready() if environment_ok else False
        unblock.tick(self, environment_ok and tools_ok)
        if not environment_ok or not tools_ok:
            self.publish_capacity_ready(enabled=False)
            return
        self.probe_broken_checks()
        self.sync_task_trees()
        self.integrate_one()
        self.import_split_plans()
        if not self.paused():
            self.dispatch()
            self.db.execute("UPDATE checks SET dispatch_ticks=dispatch_ticks+1 WHERE state='running'")
            self._commit()
        else:
            self.publish_capacity_ready(enabled=False)

    def machine_admission(self, essential=False, record=False, read_only=False):
        try:
            view = self.capacity.admission(essential=essential, read_only=read_only)
        except capacity.CapacityError as exc:
            view = {'load': None, 'cpu_count': None, 'load_limit': None, 'gate': None,
                    'idle_pct': None, 'min_idle_pct': None, 'rule': 'unavailable',
                    'deferred': True, 'reason': str(exc)}
        if record and not essential:
            previous = self.setting('machine_deferred')
            episode = view['rule']
            if view['deferred']:
                if previous != episode:
                    self.set_setting('machine_deferred', episode)
                    self.event(None, 'deferred: ' + view['reason'])
            elif previous:
                self.db.execute("DELETE FROM settings WHERE key='machine_deferred'")
                self.event(None, 'machine admission resumed')
        return view

    def machine_load_text(self, view):
        if view['load'] is None:
            return view['reason']
        return 'machine load %.2f; limit %.2f; %d CPUs; idle %s; minimum %s; %s' % (
            view['load'], view['load_limit'], view['cpu_count'],
            'unavailable' if view.get('idle_pct') is None else '%.1f%%' % view['idle_pct'],
            'unavailable' if view.get('min_idle_pct') is None else '%.1f%%' % view['min_idle_pct'],
            'deferred: ' + view['reason'] if view['deferred'] else 'admission available')

    def provider_has_capacity(self, provider, read_only=False):
        handed_off = {r[0] for r in self.db.execute('SELECT job_id FROM checks WHERE job_id IS NOT NULL')}
        busy = [j for j in self.live_jobs(provider)
                if not (j.get('state') == 'completing' and j.get('kind') == 'build' and j.get('id') in handed_off)]
        if self.cfg.max_active and len(busy) >= self.cfg.max_active:
            return False
        shared = self.provider_capacity(provider, read_only=read_only)
        return not shared.get('capacity_error') and not shared.get('reservation_reason') and (
            not shared['effective_limit'] or shared['machine_active_jobs'] < shared['effective_limit'])

    def provider_capacity(self, provider, read_only=False):
        try:
            return self.capacity.snapshot(provider, self.live_jobs(), read_only=read_only or self._capacity_read_only)
        except capacity.CapacityError as exc:
            return {'machine_active_jobs': 0, 'machine_max_per_provider': None, 'effective_limit': None,
                    'capacity_reason': str(exc), 'capacity_error': True, 'backoff_until': 0}

    def capacity_share_lines(self, shared):
        return ['%s (%s): share %d/%s; reserved minimum %d; priority %d; ready %s; reservation deferrals %d%s' % (
            share['project'], share['supervisor'], share['active_jobs'],
            share['share_limit'] if share['share_limit'] is not None else 'unlimited', share['reserved_min'],
            share['priority'], 'yes' if share['ready'] else 'no', share['deferrals'],
            '; deferred: ' + share['reservation_reason'] if share['reservation_reason'] else '')
            for share in shared.get('supervisors', [])]

    def build_candidates(self, provider):
        tasks = self.tasks("state='queued' AND hold_reason IS NULL AND NOT EXISTS "
                           "(SELECT 1 FROM checks WHERE task_id=tasks.id AND state IN ('running','finished'))")
        tasks = [task for task in tasks if not self.main_sync_pending(task) and not self.check_dispatch_paused(task)]
        preferred = [t for t in tasks if t['provider'] == provider]
        fallback = [t for t in tasks if t['provider'] != provider and self.unstarted_build(t)
                    and not self.provider_has_capacity(t['provider'])]
        return preferred + fallback

    def unstarted_build(self, task):
        return (not any(task.get(k) for k in ('attempt', 'base_sha', 'candidate_sha', 'build_worktree', 'escalation'))
                and not self.db.execute('SELECT 1 FROM jobs WHERE task_id=? LIMIT 1', (task['id'],)).fetchone())

    def switch_build_provider(self, task, provider):
        with self.tx(immediate=True):
            current = self.task(task['id'])
            if (current['state'] != 'queued' or current['hold_reason'] or self.active_check(current['id'])
                    or not self.unstarted_build(current) or current['provider'] != task['provider']):
                return None
            self.db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',
                            ('provider_preference:' + task['id'], task['provider']))
            self.upd(task['id'], provider=provider)
            self.event(task['id'], 'provider switch: %s -> %s; preferred provider at session capacity; unstarted build'
                       % (task['provider'], provider))
        return self.task(task['id'])

    def capacity_waits(self):
        if self.paused() or self.setting('toolchain_question'):
            return []
        t = now()
        eligible = {}
        for provider in self.cfg.providers:
            row = self.provider_row(provider)
            if row['auth_blocked'] or (row['cooldown_until'] or 0) > t:
                continue
            for tid in self.ready_work(provider, t, read_only=True):
                eligible.setdefault(tid, []).append(provider)
        waits = []
        for tid, providers in eligible.items():
            if all(not self.provider_has_capacity(p, read_only=True) for p in providers):
                reservations = [self.provider_capacity(p, read_only=True).get('reservation_reason') for p in providers]
                waits.append({'task': tid, 'providers': providers,
                              'reason': '; '.join(r for r in reservations if r) or
                              'session capacity reached for %s' % ', '.join(providers)})
        return waits

    def publish_capacity_ready(self, enabled=True):
        t = now()
        enabled = enabled and not self.paused() and not self.setting('toolchain_question')
        ready = {}
        for provider in self.cfg.providers:
            row = self.provider_row(provider)
            ready[provider] = bool(enabled and not row['auth_blocked'] and (row['cooldown_until'] or 0) <= t
                                   and self.ready_work(provider, t, read_only=True))
        try:
            self.capacity.publish(ready, self.live_jobs())
            return True
        except capacity.CapacityError as exc:
            self.event(None, 'machine readiness publication deferred: %s' % exc)
            return False

    def record_share_deferral(self, provider):
        try:
            reason = self.capacity.defer(provider)
        except capacity.CapacityError:
            return
        key = 'share_deferred:' + provider
        if reason and self.setting(key) != reason:
            self.set_setting(key, reason)
            self.event(None, 'machine share deferred dispatch (no attempt used): ' + reason)
        elif not reason and self.setting(key):
            self.db.execute('DELETE FROM settings WHERE key=?', (key,))
            self.event(None, 'machine share admission resumed: ' + provider)

    def dispatch(self):
        journal.refresh_dependencies(self)
        if not self.publish_capacity_ready():
            return
        t_now = now()
        scores = self.schedule()['scores']
        for provider in self.cfg.providers:
            if not self.provider_has_capacity(provider):
                if self.ready_work(provider, t_now, read_only=True):
                    self.record_share_deferral(provider)
                continue
            if self.setting('share_deferred:' + provider):
                self.record_share_deferral(provider)
            prow = self.provider_row(provider)
            if prow['auth_blocked'] or (prow['cooldown_until'] or 0) > t_now:
                continue
            queue = self.dispatch_queue(provider, t_now, scores)
            if not queue:
                continue
            pick, kind = queue[0]
            if self.machine_admission(essential=kind == 'answer', record=True)['deferred']:
                continue
            ok, detail = self.verify_login(provider)
            if not ok:
                q = '%s. Provider work is paused until resolved; then run `autopilot.py resume --provider %s`.' % (detail, provider)
                self.db.execute('UPDATE providers SET auth_blocked=1, question=? WHERE name=?', (q, provider))
                self.db.commit()
                self.event(None, 'provider %s auth blocked: %s' % (provider, detail))
                continue
            try:
                if kind == 'build':
                    if pick['provider'] != provider:
                        pick = self.switch_build_provider(pick, provider)
                        if pick is None:
                            continue
                    self.launch_build(pick)
                else:
                    self.launch_review(pick, provider)
            except (CapacityDeferred, capacity.CapacityError) as e:
                self.db.rollback()
                if not self.machine_admission(record=True)['deferred']:
                    self.event(pick['id'], 'machine capacity deferred dispatch (no attempt used): %s' % e)
            except GuardBusy as e:
                self.db.rollback()
                self.upd(pick['id'], cooldown_until=now() + max(self.cfg.guard_retry * 4, 1))
                self.event(pick['id'], 'guard busy, will retry (no attempt used): %s' % e)
            except (SupervisorError, OSError, ValueError) as e:
                self.db.rollback()
                if self.task(pick['id'])['state'] == pick['state']:
                    self.infra_failure(pick, 'prepare_%s' % kind, str(e))
        self.publish_capacity_ready()
