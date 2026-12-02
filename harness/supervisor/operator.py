class OperatorMixin:
    def status_data(self):
        tasks = self.tasks()
        jobs = self.live_jobs()
        provs = [dict(r) for r in self.db.execute('SELECT * FROM providers').fetchall()]
        for provider in provs:
            provider['active_jobs'] = sum(j['provider'] == provider['name'] for j in jobs)
            provider['max_active'] = self.cfg.max_active
            provider.update(self.provider_capacity(provider['name'], read_only=True))
        events = [dict(r) for r in self.db.execute('SELECT * FROM events ORDER BY id DESC LIMIT 15').fetchall()]
        busy = ('building', 'review_pending', 'reviewing', 'approved', 'integrating')
        runnable = [t for t in tasks if not t['hold_reason']
                    and (t['state'] in busy or (t['state'] == 'queued' and self.deps_done(t)))]
        idle = not jobs and not runnable and not self.running_checks()
        if idle and tasks and all(t['state'] in ('done', 'superseded') for t in tasks):
            milestone = 'milestone queue exhausted: idle, awaiting planning (this is NOT full game completion)'
        elif idle:
            milestone = 'idle: no runnable work; remaining tasks are held, blocked or waiting on dependencies'
        else:
            milestone = 'active'
        questions = [{'task': t['id'], 'question': t['question']} for t in tasks if t['question'] and t['state'] == 'blocked']
        questions += [{'task': t['id'], 'question': t['question']} for t in tasks
                      if t.get('split_plan') and t['state'] == 'done' and t['question']]
        questions += [{'provider': p['name'], 'question': p['question']} for p in provs if p['auth_blocked']]
        if self.setting('toolchain_question'):
            questions.insert(0, {'task': 'toolchain', 'question': self.setting('toolchain_question')})
        questions += [{'task': r[0].split(':', 1)[1], 'question': r[1]} for r in self.db.execute(
            "SELECT key,value FROM settings WHERE key LIKE 'curation_error:%'")]
        questions += [{'task': 'health', 'question': m} for m in self.health_alerts().values()]
        t = now()
        for j in jobs:
            activity = self.job_activity(j, t)
            j.update(activity_age_seconds=activity['age_seconds'], activity_evidence=activity['evidence'])
        check_jobs = [dict(c, age_seconds=int(t - (c['started_at'] or c['created_at'] or t))) for c in self.running_checks()]
        disputes = [{'task': x['id'], 'finding': f['id'], 'severity': f.get('severity'), 'upheld': f.get('upheld'),
                     'criterion': self.criterion_text(x, f)} for x in tasks if x['state'] == 'blocked'
                    for f in self.contested_findings(x)]
        repair_size = [dict(r) for r in self.db.execute(
            "SELECT at, task_id, message FROM events WHERE message LIKE 'REPAIR SIZE:%' ORDER BY id DESC LIMIT 10")][::-1]
        distances = self.tree_distances()
        order = self.merge_order()
        positions = {task['id']: position for position, task in enumerate(order, 1)}
        for task in tasks:
            task['behind_main'] = next((tree['behind_main'] for tree in distances if tree['task'] == task['id']), None)
            task['merge_order_position'] = positions.get(task['id'])
            task['main_sync_deferred'] = self.main_sync_deferred(task, order)
        admission = self.machine_admission(read_only=True)
        admission['deferral_episodes_24h'] = self.db.execute(
            "SELECT COUNT(*) FROM events WHERE at>=? AND message LIKE 'deferred:%'", (t - 86400,)).fetchone()[0]
        return {'paused': self.paused(), 'supervisor_pid': self.lock_holder(), 'milestone': milestone, 'check_jobs': check_jobs,
                'blocks': unblock.rows(self),
                'task_trees': distances, 'main_behind_alert_commits': self.cfg.main_behind_alert,
                'machine_admission': admission, 'check_reuse_24h': self.check_reuse_stats(),
                'disputes': disputes, 'repair_size': repair_size, 'capacity_waits': self.capacity_waits(), 'integration_lease': self.integration_lease_status(),
                'schedule': self.ready_scores(tasks),
                'planner': json.loads(self.setting('planner_status', 'null')), 'escalations': self.escalation_records(),
                'memory': journal.counts(self), 'flaky_checks': self.check_ledger('flaky:'),
                'broken_checks': self.check_ledger('broken_check:'), 'human_checks': self.pending_human_checks(),
                'superseded': [t for t in tasks if t['state'] == 'superseded'],
                'rejected_tasks': [dict(entry, task=label) for label, entry in self.tasks_rejected().items()],
                'held': [t for t in tasks if t['hold_reason']], 'tasks': tasks, 'live_jobs': jobs,
                'providers': provs, 'questions': questions, 'events': events[::-1]}

    def print_status(self, as_json=False):
        d = self.status_data()
        if as_json:
            print(redact(json.dumps(d, indent=2, default=str)))
            return
        for entry in d['flaky_checks']:
            print('flaky: %s x%d (24h %d)' % (entry['test'], entry['count'], len(entry['recent'])))
        for entry in d['broken_checks']:
            if entry['active']:
                print('MAIN BROKEN: %s %s' % (' '.join(entry['command']), entry['signature']))
        print('supervisor: %s   paused: %s   %s' % ('running pid %s' % d['supervisor_pid'] if d['supervisor_pid'] else 'not running',
                                                   d['paused'], d['milestone']))
        print('%s; %d deferral episodes in 24h' % (self.machine_load_text(d['machine_admission']),
                                                   d['machine_admission']['deferral_episodes_24h']))
        reuse = d['check_reuse_24h']
        print('checks in 24h: %d runs, %d reuses, %.1f estimated minutes saved' %
              (reuse['runs'], reuse['reuses'], reuse['estimated_minutes_saved']))
        if d.get('planner'):
            planner = d['planner']
            print('planner: %s   %s' % (planner['state'], planner['reason']))
        print('%-6s %-15s %-7s %-4s %-12s %-12s %-12s %s' % ('task', 'state', 'prov', 'att', 'base', 'candidate', 'reviewed', 'pr'))
        for t in d['tasks']:
            print('%-6s %-15s %-7s %-4s %-12s %-12s %-12s %s' % (
                t['id'], t['state'] + (' (held)' if t['hold_reason'] else ''), t['provider'], '%s/%s' % (t['attempt'], self.cfg.max_attempts),
                (t['base_sha'] or '-')[:12], (t['candidate_sha'] or '-')[:12], (t['reviewed_sha'] or '-')[:12],
                t['pr_number'] or '-'))
        for t in d['superseded']:
            print('superseded %s by %s: %s' % (t['id'], ', '.join(t['superseded_by']), t['question']))
        for t in d['tasks']:
            if t['merge_order_position'] is not None:
                print('merge order %s: %d%s' % (t['id'], t['merge_order_position'],
                                               '; main sync waits for front' if t['main_sync_deferred'] else ''))
        for tree in d['task_trees']:
            print('tree %s behind main: %s%s' % (tree['task'], tree['behind_main'] if tree['behind_main'] is not None
                                               else 'unknown', '; ' + tree['error'] if tree.get('error') else ''))
        for r in d['rejected_tasks']:
            print('rejected %s: %s (tasks file %s%s)' % (r['task'], r['reason'], str(r.get('digest'))[:12],
                                                       '; started task keeps its recorded definition' if r.get('started') else ''))
        for t in d['held']:
            if not rejection_held(t):
                print('held %s: %s' % (t['id'], t['hold_reason']))
        for row in d['blocks']:
            print('block %s %s age %.1fh: %s' % (row['class'], row['task'], row['age_seconds'] / 3600, row['strategy']))
        for t in d['tasks']:
            c = t.get('conflict') or {}
            if c.get('state') in ('pending', 'merging', 'resolved') and t['state'] not in ('done', 'superseded'):
                print('conflict %s: %s with main %s in %s' % (t['id'], c['state'], str(c.get('main'))[:12],
                                                             ', '.join(c.get('files') or [])))
        for j in d['live_jobs']:
            print('live job %s: %s %s by %s pid=%s since %s activity %s ago dir=%s' % (
                j['id'], j['task_id'], j['kind'], j['provider'], j['pid'], iso(j['started_at']),
                duration_text(j['activity_age_seconds']), j['job_dir']))
            print('  activity: %s' % j['activity_evidence'])
        for c in d['check_jobs']:
            print('check job %s: %s %s for %s pid=%s age %dm%02ds dir=%s' % (
                c['id'], c['task_id'], c['kind'], c['key'], c['pid'], c['age_seconds'] // 60, c['age_seconds'] % 60,
                c['check_dir']))
        for p in d['providers']:
            print('provider %s: %d active; limit %s' % (p['name'], p['active_jobs'], p['max_active'] or 'unlimited'))
            print('  machine: %d active; effective limit %s; %s' % (
                p['machine_active_jobs'], 'unavailable' if p.get('capacity_error') else p['effective_limit'] or 'unlimited',
                p['capacity_reason']))
            for line in self.capacity_share_lines(p):
                print('  ' + line)
            if p['auth_blocked'] or (p['cooldown_until'] or 0) > now():
                print('provider %s: %s%s' % (p['name'], 'AUTH BLOCKED ' if p['auth_blocked'] else '',
                                             'cooldown until %s' % iso(p['cooldown_until']) if (p['cooldown_until'] or 0) > now() else ''))
        for wait in d['capacity_waits']:
            print('ready %s waiting only for capacity: %s' % (wait['task'], wait['reason']))
        path = d['schedule']['critical_path']
        print('critical path: %s' % (' -> '.join(path) + ' (%d tasks)' % len(path) if path else 'none'))
        for r in d['schedule']['ready']:
            reasons = ['%d dependents' % r['dependents']] + (['playtest gate'] if r['playtest'] else []) + (
                ['in flight'] if r['in_flight'] else []) + (['priority %d' % r['priority']] if r['priority'] else [])
            print('ready %s %s score %d: %s; providers %s' % (r['task'], r['kind'], r['score'], ', '.join(reasons),
                                                            ', '.join(r['providers'])))
        if d['integration_lease']:
            print(self.integration_lease_text(d['integration_lease']))
        for e in d['escalations']:
            print('escalation %s: %s -> %s after %s rejected builds at %s; outcome %s' % (
                e['task'], e['from'], e['to'], e['after'], iso(e['at']), e['outcome']))
        for x in d['disputes']:
            print('dispute %s %s [%s]: upheld %s times; awaiting operator (criterion %s)' % (
                x['task'], x['finding'], x['severity'], x['upheld'], redact(x['criterion'])[:200]))
        for e in d['repair_size']:
            print('repair size %s at %s: %s' % (e['task_id'], iso(e['at']), e['message'][len('REPAIR SIZE: '):]))
        for q in d['questions']:
            print('QUESTION %s: %s' % (q.get('task') or q.get('provider'), redact(q['question'])))
        memory = d['memory']
        print('lessons: %d raw, %d curated, %d retired, %d duplicates; follow-ups: %d raw, %d open, %d closed'
              % (memory['lessons']['raw'], memory['lessons']['curated'], memory['lessons']['retired'],
                 memory['lessons']['duplicates'], memory['followups']['raw'], memory['followups']['open'],
                 memory['followups']['closed']))
        for e in d['events'][-8:]:
            print('  %s [%s] %s' % (iso(e['at']), e['task_id'] or '-', redact(e['message'])[:200]))


    def doctor(self):
        results = []

        def check(name, ok, detail=''):
            results.append((name, bool(ok), detail))
        check('python >= 3.9', sys.version_info >= (3, 9), sys.version.split()[0])
        check('billing is subscription-login-only, api_fallback false', self.cfg.billing_ok)
        check('state_dir outside repo/worktrees', True, str(self.state_dir))
        for name, entry in self.cfg.worker_secrets.items():
            status, _ = worker_secret(name, entry, self.cfg.secret_roots)
            check('worker secret %s' % name, status == 'present', status)
        rc, out, err = run_cmd([self.cfg.git, '-C', str(self.cfg.repo), 'rev-parse', '--git-common-dir'], timeout=30)
        check('repo is a git checkout', rc == 0, str(self.cfg.repo))
        if self.cfg.private_data:
            data = self.cfg.private_data
            try:
                target = Path(data['path'])
                exists = target.is_dir() and target.resolve() == target
                size = '%d bytes' % private_data_size(target) if exists else 'size unavailable (directory missing or changed)'
                check('private_data persistent directory', exists, '%s; %s' % (target, size))
            except OSError as e:
                check('private_data persistent directory', False, '%s; size unavailable: %s' % (data['path'], e))
            try:
                ignored = self.private_data_ignored(self.cfg.repo)
                check('private_data mount gitignored in repo', ignored,
                      '%s; gitignored=%s' % (data['mount'], ignored))
            except (SupervisorError, OSError) as e:
                check('private_data mount gitignored in repo', False, str(e))
        rc, out, err = run_cmd([self.cfg.git, '-C', str(self.cfg.repo), 'remote', 'get-url', self.cfg.remote], timeout=30)
        check('remote %s configured' % self.cfg.remote, rc == 0)
        check('worktree-guard executable', os.access(self.cfg.guard, os.X_OK), self.cfg.guard)
        try:
            check('tasks file valid', bool(self.cfg.load_tasks()), str(self.cfg.tasks_file))
        except (SupervisorError, OSError, ValueError) as e:
            check('tasks file valid', False, str(e))
        rc, out, err = self.gh('auth', 'status')
        check('gh authenticated', rc == 0)
        rc, out, err = self.gh('repo', 'view', self.cfg.github_repo, '--json', 'isPrivate,visibility')
        try:
            private = rc == 0 and json.loads(out).get('isPrivate') is True
        except ValueError:
            private = False
        check('GitHub repo is private', private, self.cfg.github_repo)
        for name, p in self.cfg.providers.items():
            exe = p.get('executable', '')
            check('%s executable' % name, os.access(exe, os.X_OK), exe)
            ok, detail = self.verify_login(name) if os.access(exe, os.X_OK) else (False, 'missing')
            check('%s subscription login' % name, ok, detail)
        if self.cfg.host_guard:
            try:
                guard = hostguard.install(self.state_dir / 'hostguard')
                check('host guard installed', os.access(guard / 'bin' / 'open', os.X_OK), str(guard))
            except OSError as e:
                check('host guard installed', False, str(e))
        else:
            check('host guard', True, 'disabled by config host_guard: false')
        problems = self.toolchain_problems()
        check('supervisor check tools run', not problems, '; '.join(problems) or ', '.join(self.required_tools()))
        stripped = sorted(k for k in os.environ if k not in child_env())
        provider_vars = [k for k in stripped if PROVIDER_PREFIX_RE.match(k) or SECRET_NAME_RE.search(k)]
        check('child env scrubbed', all(k not in child_env() for k in provider_vars),
              '%d variables withheld from model jobs (names only): %s' % (len(stripped), ', '.join(provider_vars[:12])))
        width = max(len(r[0]) for r in results)
        for name, ok, detail in results:
            print('%s  %-*s  %s' % ('PASS' if ok else 'FAIL', width, name, redact(detail)))
        return all(ok for _, ok, _ in results)


    def operator_task(self, command, task_id, reason=None, by=()):
        if command != 'release' and (not reason or not reason.strip()):
            raise SupervisorError('a nonempty reason is required')
        reason = clip(reason.strip(), 4000) if reason else None
        with self.tx(immediate=True):
            task = self.task(task_id)
            if not task:
                raise SupervisorError('unknown task %s' % task_id)
            if task['state'] in ('done', 'superseded'):
                raise SupervisorError('task %s is %s' % (task_id, task['state']))
            if command in ('hold', 'release'):
                self.refuse_rejected(task)
            if command == 'block':
                self.block(task, reason)
            elif command == 'supersede':
                by = list(dict.fromkeys(by))
                if not by or task_id in by or any(not self.task(tid) for tid in by):
                    raise SupervisorError('replacement IDs must name existing tasks other than %s' % task_id)
                def reaches(tid, seen):
                    if tid == task_id:
                        return True
                    if tid in seen:
                        return False
                    other = self.task(tid)
                    return any(reaches(dep, seen | {tid}) for dep in
                               (other['depends_on'] or []) + (other.get('superseded_by') or []))
                if any(reaches(tid, set()) for tid in by):
                    raise SupervisorError('replacement tasks would create a dependency cycle')
                fields = {}
                if task.get('escalation'):
                    fields['escalation'] = dict(task['escalation'], outcome='superseded', outcome_at=now())
                self.upd(task_id, state='superseded', superseded_by=by, hold_reason=None, question=reason, **fields)
                unblock.resolved(self, task_id, 'superseded')
            elif command == 'hold':
                if task['integration_phase'] == 'merge_requested':
                    raise SupervisorError('task %s already requested a merge; wait for its verified outcome before holding' % task_id)
                self.upd(task_id, hold_reason=reason)
                unblock.record_block(self, self.task(task_id))
            elif command == 'release':
                if not task['hold_reason']:
                    raise SupervisorError('task %s is not held' % task_id)
                self.upd(task_id, hold_reason=None)
            else:
                raise SupervisorError('unknown operator command %s' % command)
            if command in ('hold', 'supersede'):
                self.settle_integration_lease()
                prefix = 'limit:' + task_id + ':'
                for code, message in self.health_alerts().items():
                    if code == 'approved:' + task_id or code.startswith(prefix):
                        self.db.execute('DELETE FROM settings WHERE key=?', ('health:' + code,))
                        self.event(task_id, 'health resolved: ' + message)
            detail = ' by %s' % ', '.join(by) if command == 'supersede' else ''
            self.event(task_id, 'operator %s%s: %s (evidence kept)' % (
                command, detail, reason if command != 'release' else task['hold_reason']))
        if command == 'supersede':
            self.sweep_private_tasks()

    def refuse_rejected(self, task):
        if rejection_held(task):
            raise SupervisorError('task %s: %s' % (task['id'], task['hold_reason']))

    def withdraw_finding(self, task_id, finding_id, reason):
        if not reason or not reason.strip():
            raise SupervisorError('a nonempty reason is required')
        reason = clip(reason.strip(), 4000)
        with self.tx(immediate=True):
            task = self.task(task_id)
            if not task:
                raise SupervisorError('unknown task %s' % task_id)
            if task['state'] in ('done', 'superseded'):
                raise SupervisorError('task %s is %s' % (task_id, task['state']))
            punch = [dict(f) for f in task.get('punch_list') or []]
            match = [f for f in punch if f.get('id') == finding_id and f.get('status') == 'unresolved']
            if not match:
                raise SupervisorError('task %s has no unresolved finding %s' % (task_id, finding_id))
            match[0].update(status='withdrawn', withdrawn_by='operator', withdrawn_reason=reason)
            findings = [f for f in task.get('findings') or [] if f.get('id') != finding_id]
            fields = {}
            if task['state'] == 'blocked' and task['candidate_sha'] and not any(
                    f.get('status') == 'unresolved' and f.get('severity') in ('blocking', 'major') for f in punch):
                fields['reviewed_sha'] = None
            self.upd(task_id, punch_list=punch, findings=findings, **fields)
            self.event(task_id, 'operator withdrew finding %s: %s (evidence kept)' % (finding_id, reason))

    @staticmethod
    def shell_path(path):
        path = Path(path).absolute()
        try:
            rel = path.relative_to(Path.home())
        except ValueError:
            return shlex.quote(str(path))
        return '~/' + shlex.quote(str(rel))

    def answer_command(self, task_id, recommended):
        cmd = 'python3 %s --config %s answer %s' % (self.shell_path(__file__), self.shell_path(self.cfg.path), shlex.quote(task_id))
        return cmd + (' --accept-recommendation' if recommended else ' "ANSWER"')

    def worker_question_block(self, task, res):
        question = res['question'] or res['summary']
        return block_question('worker_question', question, self.answer_command(task['id'], recommendation_of(question)))

    def announce_worker_question(self, task_id, question):
        self.event(task_id, supervisor_event('blocked', '%s | Worker question: %s' % (
            self.answer_command(task_id, recommendation_of(question)), question.replace('\n', ' '))))

    def worker_question(self, task):
        res = task.get('last_build_result') or {}
        if res.get('status') == 'blocked' and parse_supervisor_message(task['question'])['kind'] == 'worker_question':
            return res.get('question') or res.get('summary') or ''
        return None

    def auto_answer_plan(self, task, res):
        if task['id'].startswith(unblock.PREFIX):
            return None
        question = res.get('question') or ''
        context = '%s\n%s' % (question, res.get('summary') or '')
        if (not self.cfg.answer_worker_questions or res.get('status') != 'blocked' or task['hold_reason']
                or (task['attempt'] or 0) >= self.cfg.max_attempts or not recommendation_of(question)
                or SENSITIVE_QUESTION_RE.search(context)):
            return None
        message = parse_supervisor_message(question)
        paths, configs = message['requested_paths'], message['config_requests']
        if (not paths and not configs or len(message['recommendations']) != 1
                or message['event'] or message['kind']):
            return None
        recommendations, prose = [], []
        for kind, value, valid in message['request_lines']:
            if not valid:
                return None
            if kind == 'config' and not safe_config_request(*value):
                return None
            if kind == 'recommendation':
                recommendations.append(value)
            elif kind == 'prose':
                prose.append(value)
        if (len(recommendations) != 1 or len({key for key, _ in configs}) != len(configs)
                or not request_only_recommendation(recommendations[0], paths, configs)
                or not request_only_context('\n'.join(prose), paths, configs, task['id'])
                or not request_only_context(res.get('summary') or '', paths, configs, task['id'])):
            return None
        try:
            paths, _ = normalized_owned_paths(paths, self.cfg.protected)
        except SupervisorError:
            return None
        config_files = set()
        if configs:
            try:
                config_files = {str(Path(self.cfg.path).resolve().relative_to(self.cfg.repo)), Path(self.cfg.path).name}
            except ValueError:
                config_files = {Path(self.cfg.path).name}
        if protected_mentions(context, self.cfg.protected, config_files):
            return None
        tasks = self.tasks()
        by_id = {t['id']: t for t in tasks}
        others = [(t['id'], p) for t in tasks if t['id'] != task['id'] and t['state'] != 'done'
                  and not ownership_transferred(t, by_id) for p in t['owned_paths'] or []]
        for path in [] if self.cfg.allow_owned_overlap else paths:
            parts = Path(path).parts
            if any(parts[:len(Path(o).parts)] == Path(o).parts or Path(o).parts[:len(parts)] == parts for _, o in others):
                return None
        if any(key not in self.cfg.operator_config_keys or key.split('.')[0] in SAFETY_CONFIG_KEYS for key, _ in configs):
            return None
        return {'paths': paths, 'configs': configs}

    def answer(self, task_id, text=None, add_owned=(), accept_recommendation=False, automatic=None, provisional=False):
        text = (text or '').strip()
        if not text and not accept_recommendation:
            raise SupervisorError('an answer text or --accept-recommendation is required')
        with self.tx(immediate=True):
            task = self.task(task_id)
            if not task:
                raise SupervisorError('unknown task %s' % task_id)
            if task['state'] != 'blocked':
                raise SupervisorError('task %s is %s, not blocked' % (task_id, task['state']))
            self.refuse_rejected(task)
            if automatic and self.auto_answer_plan(task, task.get('last_build_result') or {}) != automatic:
                raise SupervisorError('worker request is no longer safe to answer automatically')
            question = self.worker_question(task)
            recommendation = None
            if accept_recommendation:
                recommendation = recommendation_of(question)
                if not recommendation:
                    raise SupervisorError('task %s has no worker recommendation to accept' % task_id)
            requested = requested_owned_paths(question) if accept_recommendation else []
            if task_id.startswith(unblock.PREFIX) and (add_owned or requested):
                raise SupervisorError('bounded recovery task %s cannot gain owned paths' % task_id)
            add_owned, normalizations = normalized_owned_paths([*add_owned, *requested], self.cfg.protected)
            date = time.strftime('%Y-%m-%d')
            if automatic:
                granted = []
                if add_owned:
                    granted.append('owned paths extended with %s' % ', '.join(add_owned))
                for key, change in automatic.get('configs') or []:
                    granted.append('operator config request %s: %s recorded for %s; do not edit protected config'
                                   % (key, change, self.cfg.operator))
                line = ('Operator answer (%s, automatic): accepted the worker recommendation only for these requests: %s. '
                        'All other acceptance criteria and protected paths are unchanged.' % (date, '; '.join(granted)))
            else:
                body = (['accepted the worker recommendation: %s' % recommendation] if recommendation else []) + ([text] if text else [])
                asked = ' to "%s"' % clip(question.replace('\n', ' '), 600) if question else ''
                line = 'Operator answer (%s)%s: %s' % (date, asked, '; '.join(body))
            if normalizations:
                line += '; owned path normalization: %s' % '; '.join(normalizations)
            line = redact(clip(line, 4000))
            owned = list(dict.fromkeys(list(task['owned_paths'] or []) + add_owned))
            fields = dict(state='queued', acceptance=list(task['acceptance'] or []) + [line], owned_paths=owned,
                          approved_sha=None, integration_phase=None, question=None, cooldown_until=0)
            if not automatic and not provisional:
                fields.update(attempt=0, review_attempt=0, integration_attempt=0, infra_failures=0)
                self.reset_integration_rounds(task_id)
            if task.get('escalation'):
                fields['escalation'] = dict(task['escalation'], outcome='pending', outcome_at=now())
            self.resume_main_sync(task)
            self.upd(task_id, **fields)
            unblock.resolved(self, task_id, 'assumed, revisit' if provisional else 'answered')
            added = '; added owned paths %s' % ', '.join(add_owned) if add_owned else ''
            if provisional:
                self.event(task_id, 'reviewed provisional answer -> queued (tree, candidate and attempt counters kept): %s' % line)
            elif automatic:
                self.event(task_id, supervisor_event('auto_answered', '%s -> queued (tree and candidate kept): %s' % (added, line)))
                for key, change in automatic.get('configs') or []:
                    self.event(task_id, 'CONFIG REQUEST: %s: %s' % (key, clip(change, 1000)))
            else:
                self.event(task_id, 'operator answer%s -> queued (tree and candidate kept; attempt counters reset): %s'
                           % (added, line))
        return line

    def resume(self, provider=None, task_id=None):
        if provider:
            self.db.execute('UPDATE providers SET auth_blocked=0, question=NULL WHERE name=?', (provider,))
            self._commit()
            self.event(None, 'provider %s auth block cleared by operator' % provider)
        if task_id:
            with self.tx(immediate=True):
                t = self.task(task_id)
                if not t:
                    raise SupervisorError('unknown task %s' % task_id)
                if t['state'] != 'blocked':
                    raise SupervisorError('task %s is %s, not blocked' % (task_id, t['state']))
                self.refuse_rejected(t)
                resolving = (t.get('conflict') or {}).get('state') in ('pending', 'merging')
                state = 'approved' if t['approved_sha'] and t['approved_sha'] == t['candidate_sha'] else (
                    'review_pending' if t['candidate_sha'] and not t['reviewed_sha'] and not resolving else 'queued')
                fields = {}
                if t.get('escalation'):
                    fields['escalation'] = dict(t['escalation'], outcome='pending', outcome_at=now())
                self.resume_main_sync(t)
                self.upd(task_id, state=state, attempt=0, review_attempt=0, integration_attempt=0, infra_failures=0,
                         question=None, cooldown_until=0, **fields)
                self.reset_integration_rounds(task_id)
                unblock.resolved(self, task_id, 'resumed')
                self.event(task_id, 'unblocked by operator -> %s (attempt counters reset; evidence kept)' % state)
        if not provider and not task_id:
            self.db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('paused', '0')")
            self._commit()
            self.event(None, 'dispatch resumed')

    def operator_target(self, task_id):
        task = self.task(task_id)
        if not task:
            raise SupervisorError('unknown task %s' % task_id)
        if task['state'] in ('done', 'superseded'):
            raise SupervisorError('task %s is %s' % (task_id, task['state']))
        return task

    def amend(self, task_id, add_owned=(), remove_owned=(), reason=None):
        add_owned, remove_owned = list(add_owned or []), list(dict.fromkeys(remove_owned or []))
        if not add_owned and not remove_owned:
            raise SupervisorError('amend needs --add-owned or --remove-owned paths')
        reason = clip(' '.join((reason or '').split()), 2000)
        with self.tx(immediate=True):
            task = self.operator_target(task_id)
            if task_id.startswith(unblock.PREFIX) and add_owned:
                raise SupervisorError('bounded recovery task %s cannot gain owned paths' % task_id)
            retained = task['candidate_sha'] or task['reviewed_sha'] or task['approved_sha']
            if task['state'] in LEASE_STATES or (task['state'] == 'blocked' and retained):
                raise SupervisorError('task %s is %s with candidate %s built or reviewed under the current ownership; '
                                      'it could be reviewed or merged without ownership validation under the amended '
                                      'paths. Supersede it or wait for its outcome' % (task_id, task['state'], retained))
            added, normalizations = normalized_owned_paths(add_owned, self.cfg.protected)
            current = list(task['owned_paths'] or [])
            unknown = [p for p in remove_owned if p not in current]
            if unknown:
                raise SupervisorError('task %s does not own %s' % (task_id, ', '.join(unknown)))
            owned = [p for p in dict.fromkeys(current + added) if p not in remove_owned]
            if not owned:
                raise SupervisorError('task %s must keep at least one owned path' % task_id)
            added = [p for p in added if p not in current and p not in remove_owned]
            if owned == current:
                raise SupervisorError('task %s already owns exactly these paths' % task_id)
            changes = (['owned paths added %s' % ', '.join(added)] if added else []) + (
                ['owned paths removed %s' % ', '.join(remove_owned)] if remove_owned else [])
            if normalizations:
                changes.append('owned path normalization: %s' % '; '.join(normalizations))
            line = redact(clip('Operator amendment (%s): %s.%s' % (
                time.strftime('%Y-%m-%d'), '; '.join(changes), ' Reason: %s' % reason if reason else ''), 4000))
            self.upd(task_id, owned_paths=owned, acceptance=list(task['acceptance'] or []) + [line])
            self.event(task_id, 'operator amend: %s (evidence kept)' % line)
        return line

    def restore_attempt(self, task_id, reason, kind='build'):
        reason = clip(' '.join((reason or '').split()), 2000)
        if not reason:
            raise SupervisorError('a nonempty reason is required')
        column = ATTEMPT_COLUMNS.get(kind)
        if not column:
            raise SupervisorError('attempt kind must be one of %s' % ', '.join(ATTEMPT_COLUMNS))
        with self.tx(immediate=True):
            task = self.operator_target(task_id)
            used = task[column] or 0
            if used <= 0:
                raise SupervisorError('task %s has no counted %s attempt to restore' % (task_id, kind))
            self.upd(task_id, **{column: used - 1})
            message = 'operator restored a %s attempt (%d -> %d): %s (evidence kept)' % (kind, used, used - 1, reason)
            self.event(task_id, message)
        return message

    def note(self, task_id, text):
        text = clip(' '.join((text or '').split()), 4000)
        if not text:
            raise SupervisorError('a nonempty note is required')
        with self.tx(immediate=True):
            if not self.task(task_id):
                raise SupervisorError('unknown task %s' % task_id)
            self.event(task_id, 'operator note: %s' % text)
        return text

    def record_intervention(self, command, task_id, cause, reason):
        if cause not in INTERVENTION_CAUSES:
            raise SupervisorError('cause must be one of %s' % ', '.join(INTERVENTION_CAUSES))
        reason = clip(' '.join(redact(reason or '').split()) or command, 2000)
        self.db.execute('INSERT INTO interventions(at, project, task_id, command, cause, reason) VALUES (?,?,?,?,?,?)',
                        (now(), self.cfg.project, task_id, command, cause, reason))
        self._commit()

    def operator_command(self, args):
        command = args.command
        task_id = getattr(args, 'task', None)
        with self.tx(immediate=True):
            before = self.task(task_id) if task_id else None
            if task_id and not before:
                raise SupervisorError('unknown task %s' % task_id)
            owned_change = bool(getattr(args, 'add_owned', None) or getattr(args, 'remove_owned', None))
            if command == 'answer' and args.accept_recommendation and before:
                owned_change = owned_change or bool(requested_owned_paths(self.worker_question(before)))
            explicit = getattr(args, 'reason', None)
            if command == 'block':
                self.operator_task(command, task_id, args.reason)
                output = '%s: block' % task_id
            elif command in ('hold', 'release'):
                self.operator_task(command, task_id, args.reason if command == 'hold' else None)
                output = '%s: %s' % (task_id, command)
            elif command == 'supersede':
                by = [tid for value in args.by for tid in value.split(',') if tid]
                self.operator_task(command, task_id, args.reason, by)
                output = '%s: supersede' % task_id
            elif command == 'withdraw-finding':
                self.withdraw_finding(task_id, args.finding, args.reason)
                output = '%s: withdrew %s' % (task_id, args.finding)
            elif command == 'answer':
                line = self.answer(task_id, args.text, args.add_owned, args.accept_recommendation)
                explicit = explicit or args.text or line
                output = '%s: answered and queued\n%s' % (task_id, line)
            elif command == 'resume':
                self.resume(args.provider, task_id)
                output = 'resumed'
            elif command == 'pause':
                self.db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('paused', '1')")
                self.event(None, 'dispatch paused (live jobs keep running and are still reconciled)')
                output = 'paused'
            elif command == 'amend':
                output = '%s: %s' % (task_id, self.amend(task_id, args.add_owned, args.remove_owned, args.reason))
            elif command == 'restore-attempt':
                output = '%s: %s' % (task_id, self.restore_attempt(task_id, args.reason, args.kind))
            elif command == 'note':
                explicit = self.note(task_id, ' '.join(args.text))
                output = '%s: noted' % task_id
            else:
                raise SupervisorError('unknown operator command %s' % command)
            if not explicit and before:
                explicit = (before.get('hold_reason') if command == 'release' else None) or before.get('question')
            if not explicit and command == 'resume' and args.provider:
                explicit = 'provider %s auth block cleared' % args.provider
            cause = args.cause or ('environment' if command == 'resume' and args.provider and not task_id
                                   else infer_intervention_cause(command, before, owned_change))
            self.record_intervention(command, task_id or None, cause, explicit)
        if command == 'supersede':
            self.sweep_private_tasks()
        return output
