class JobsMixin:
    def signal_job(self, job, jd, sig):
        hit = []
        for name, pid, start in self.job_identities(job, jd):
            if not proc_alive(pid, start):
                continue
            try:
                if name == 'wrapper':
                    os.killpg(pid, sig)
                else:
                    os.kill(pid, sig)
                hit.append('%s:%d' % (name, pid))
            except (ProcessLookupError, PermissionError):
                pass
        return hit

    def job_activity(self, job, t=None):
        return job_activity(job, self.cfg.claude_projects, t)

    def observe_activity(self):
        t = now()
        if t < self._activity_next:
            return
        self._activity_next = t + ACTIVITY_SAMPLE_SECONDS
        jobs = [j for j in self.live_jobs() if j['state'] == 'running']
        table = process_table() if jobs else None
        if not table:
            return
        for job in jobs:
            alive = [(name, pid) for name, pid, start in self.job_identities(job, Path(job['job_dir'] or ''))
                     if proc_alive(pid, start)]
            if not alive:
                continue
            pgid = job['pid'] if any(name == 'wrapper' for name, _ in alive) else None
            cpu = group_cpu_seconds(table, pgid, [pid for _, pid in alive])
            previous = job['activity_cpu']
            if previous is not None and cpu >= previous + CPU_ACTIVITY_SECONDS:
                self.job_upd(job['id'], activity_cpu=cpu, activity_at=t)
            elif previous is None or cpu < previous:
                self.job_upd(job['id'], activity_cpu=cpu)

    def stalled(self, job, limit, t=None):
        if limit <= 0 or job['state'] != 'running':
            return None
        activity = self.job_activity(job, t)
        return activity if activity['age_seconds'] >= limit else None

    def enforce_timeout(self, job, task, jd):
        marker = read_json(jd / 'timeout.json')
        if marker:
            if now() - marker.get('at', 0) < self.cfg.kill_grace:
                return
            reason, limit, evidence = marker.get('reason', 'time'), marker.get('limit_seconds'), marker.get('evidence')
        else:
            limit = self.cfg.job_timeouts.get(job['kind'])
            started = job['started_at'] or job['created_at'] or now()
            reason, evidence = 'time', None
            if not limit or now() - started < limit:
                stall = self.stalled(job, self.cfg.stall_kill)
                if not stall:
                    return
                reason, limit, evidence = 'stall', self.cfg.stall_kill, stall['evidence']
        sig = signal.SIGKILL if marker else signal.SIGTERM
        hit = self.signal_job(job, jd, sig)
        record = {'at': now(), 'signal': int(sig), 'limit_seconds': limit, 'targets': hit, 'reason': reason}
        if evidence:
            record['evidence'] = evidence
        write_json(jd / 'timeout.json', record)
        if reason == 'stall':
            self.event(task['id'], 'job %d showed no provider activity for %ds (stall_kill_seconds); sent %s to %s; evidence: %s'
                       % (job['id'], limit, sig.name, ', '.join(hit) or 'no verified process', evidence))
        else:
            self.event(task['id'], 'job %d exceeded the %ds %s limit; sent %s to %s'
                       % (job['id'], limit, job['kind'], sig.name, ', '.join(hit) or 'no verified process'))

    def reconcile_jobs(self):
        for job in self.live_jobs():
            try:
                self.reconcile_job(job)
            except capacity.CapacityError as e:
                if self._tx_depth == 0:
                    self.db.rollback()
                self.event(job['task_id'], 'machine capacity reconciliation deferred: %s' % e)
            except (SupervisorError, ValueError, KeyError, OSError, TypeError) as e:


                if self._tx_depth == 0:
                    self.db.rollback()
                n = (self.job_row(job['id'])['process_errors'] or 0) + 1
                task = self.task(job['task_id'])
                with self.tx():
                    self.job_upd(job['id'], process_errors=n)
                    blocked = self.add_failure(task, 'job_processing', str(e), counted=False)
                    if blocked:
                        if self.job_row(job['id'])['state'] == 'completing':
                            self.job_upd(job['id'], state='uncertain', finished_at=now())
                    elif n >= self.cfg.max_attempts * 2:
                        self.job_upd(job['id'], state='uncertain', finished_at=now())
                        self.block(task, 'Job %d could not be processed after %d tries; work preserved in %s.'
                                   % (job['id'], n, job['worktree']))
                    else:
                        self.event(job['task_id'], 'job %d processing error %d (will retry): %s' % (job['id'], n, e))

    def job_row(self, jid):
        return dict(self.db.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone())

    def job_identities(self, job, jd):

        ids = []
        if job['pid']:
            ids.append(('wrapper', job['pid'], job['proc_start']))
        for name, fname in (('exec', 'launched.json'), ('provider', 'provider.json')):
            rec = read_json(jd / fname) if job['job_dir'] else None
            if rec and rec.get('pid'):
                ids.append((name, rec['pid'], rec.get('start')))
        return ids

    def job_running(self, job, jd):

        for name, pid, start in self.job_identities(job, jd):
            child = self.children.get(pid) if name == 'wrapper' else None
            if child is not None:
                if child.poll() is None:
                    return name
                continue
            if proc_alive(pid, start):
                return name
        if job['job_dir'] and processes_matching(str(jd)):
            return 'process referencing job dir'
        return None

    def reconcile_job(self, job):
        jd = Path(job['job_dir'] or '')
        task = self.task(job['task_id'])
        if job['state'] == 'completing':
            return self.process_completion(job, task, jd)
        if not job['pid']:
            started = read_json(jd / 'started.json') if job['job_dir'] else None
            if started:
                self.job_upd(job['id'], pid=started['pid'], proc_start=started.get('start'), state='running',
                             started_at=started.get('at'))
                job = self.job_row(job['id'])
            else:
                if now() - (job['created_at'] or 0) < LAUNCH_GRACE_SECONDS:
                    return
                if job['job_dir'] and (processes_matching(str(jd)) or (jd / 'launched.json').exists()):
                    return self.follow_or_complete(job, task, jd)
                with self.tx(immediate=True):
                    task = self.task(job['task_id'])
                    if self.orphan_completion(job, task):
                        return
                    self.release_capacity(job)
                    self.job_upd(job['id'], state='never_started', finished_at=now())
                    self.revert_task(task, job, 'job %d claim found without a launched process; requeued (no attempt used)' % job['id'])
                if job['kind'] == 'review' and job['worktree']:
                    self.guard_finish(task, job['worktree'], 'review job %d never started' % job['id'])
                return
        return self.follow_or_complete(job, task, jd)

    def follow_or_complete(self, job, task, jd):
        alive = self.job_running(job, jd)
        if alive:
            if alive != 'wrapper' and job['note'] != 'wrapper_lost':
                self.job_upd(job['id'], note='wrapper_lost')
                self.event(task['id'], 'job %d wrapper is gone but its %s is alive; following it (slot stays held)' % (job['id'], alive))
            self.enforce_timeout(job, task, jd)
            return
        self.children.pop(job['pid'], None)
        out = self.collect_outcome(job, jd)
        with self.tx():
            self.record_host_apps(job, jd)
            self.job_upd(job['id'], state='completing', outcome=out)
        return self.process_completion(self.job_row(job['id']), task, jd)

    def record_host_apps(self, job, jd):
        try:
            hits = hostguard.scan_transcript(read_text(jd / 'stdout.log'), read_text(jd / 'stderr.log'))
        except Exception as e:
            self.event(job['task_id'], 'host_app scan of job %d failed: %s: %s' % (job['id'], type(e).__name__, redact(str(e))[:500]))
            return
        if not hits:
            return
        targets = ', '.join(sorted({h['target'] for h in hits}))
        detail = redact('%s job %d launched host apps (%s). Example command: %s. Workers must use chrome-headless-shell '
                        'with a throwaway profile, never open, osascript or /Applications binaries.'
                        % (job['kind'], job['id'], targets, ' '.join(hits[0]['command'].split())[:600]))
        self.event(job['task_id'], 'host_app finding: %s' % detail)
        self.db.execute('INSERT OR IGNORE INTO followups(at, task_id, sha, severity, file, detail) VALUES (?,?,?,?,?,?)',
                        (now(), job['task_id'], job['candidate_sha'] or job['base_sha'], 'host_app', '', clip(detail, 2000)))
        self._commit()

    def collect_outcome(self, job, jd):
        out = self.raw_outcome(job, jd)
        if out.get('kind') != 'ok' and (jd / 'timeout.json').exists():
            marker = read_json(jd / 'timeout.json') or {}
            if marker.get('reason') == 'stall':
                cause = 'killed after %ss without provider activity (stall_kill_seconds)' % marker.get('limit_seconds')
            else:
                cause = 'killed after exceeding the %s time limit' % job['kind']
            return {'kind': 'timeout', 'error': clip('%s; %s' % (cause, out.get('error', '')), 3000)}
        return out

    def raw_outcome(self, job, jd):
        if not (jd / 'launched.json').exists():
            glog = read_text(jd / 'guard.log', 4000) + read_text(jd / 'wrapper.log', 2000)
            return {'kind': 'guard_busy' if GUARD_BUSY_TEXT in glog.lower() else 'not_launched', 'error': clip(glog, 2000)}
        if read_json(jd / 'provider_exit.json') is None:
            return {'kind': 'lost', 'error': 'all job processes ended without a provider exit record (killed or crashed); '
                                             'worktree preserved for bounded repair. stderr tail: %s' % read_text(jd / 'stderr.log', 1500)}
        return self.parse_output(job, jd)

    def revert_task(self, task, job, message):

        if task['state'] in ('building', 'reviewing'):
            fields = {'state': 'queued' if job['kind'] == 'build' else 'review_pending'}
            if job['kind'] == 'review':
                fields['review_worktree'] = None
            self.upd(task['id'], expected_state=task['state'], **fields)
        self.event(task['id'], message)

    def release_capacity(self, job):
        if job.get('job_dir'):
            try:
                self.capacity.release(job['job_dir'])
            except capacity.CapacityError as exc:
                self.event(job['task_id'], 'machine capacity release deferred to stale-job reclamation: %s' % exc)

    def terminal(self, job, state, outcome=None):
        self.release_capacity(job)
        fields = {'state': state, 'finished_at': now()}
        if outcome is not None:
            fields['outcome'] = outcome
        self.job_upd(job['id'], **fields)

    def orphan_completion(self, job, task):
        expected = 'building' if job['kind'] == 'build' else 'reviewing'
        if task['state'] == expected:
            return False
        self.terminal(job, 'orphaned')
        self.event(task['id'], 'job %d finished but task is %s; result kept in %s' % (
            job['id'], task['state'], job['job_dir']))
        return True

    def process_completion(self, job, task, jd):

        out = json.loads(job['outcome'] or '{}')
        kind = out.get('kind')
        self.capacity.feedback(job['provider'], jd, kind, self.cfg.rate_backoff,
                               self.cfg.max_active, self.live_jobs())
        with self.tx(immediate=True):
            task = self.task(job['task_id'])
            if self.orphan_completion(job, task):
                return
        uncounted = kind in ('guard_busy', 'not_launched', 'rate_limit', 'auth', 'timeout')
        if uncounted and job['kind'] == 'review' and job['worktree']:
            self.guard_finish(task, job['worktree'], 'review job %d produced no review (%s)' % (job['id'], kind))
        with self.tx(immediate=True):
            task = self.task(job['task_id'])
            if self.orphan_completion(job, task):
                return
            if kind == 'guard_busy':
                with self.tx():
                    self.upd(task['id'], cooldown_until=now() + max(self.cfg.guard_retry * 4, 1))
                    self.revert_task(task, job, 'guard lock busy before model launch; retry later (no attempt used)')
                    self.terminal(job, 'guard_busy')
                return
            if kind == 'not_launched':
                with self.tx():
                    self.revert_task(task, job, 'guard run failed before model launch')
                    self.infra_failure(self.task(task['id']), 'guard_run', out.get('error'))
                    self.terminal(job, 'guard_failed')
                return
            if kind == 'timeout':
                with self.tx():
                    self.revert_task(task, job, 'job %d timed out; requeued without using an attempt (work preserved)' % job['id'])
                    self.infra_failure(self.task(task['id']), 'timeout', out.get('error'))
                    self.terminal(job, 'timed_out')
                return
            if kind == 'rate_limit':
                until = now() + self.cfg.rate_backoff
                with self.tx():
                    self.db.execute('UPDATE providers SET cooldown_until=? WHERE name=?', (until, job['provider']))
                    self.revert_task(task, job, '%s rate/usage limited; cooling down until %s (no attempt used)' % (job['provider'], iso(until)))
                    self.terminal(job, 'rate_limited')
                return
            if kind == 'auth':
                q = '%s job %d reported an authentication failure. Re-login interactively with the subscription account, ' \
                    'then run `autopilot.py resume --provider %s`.' % (job['provider'], job['id'], job['provider'])
                with self.tx():
                    self.db.execute('UPDATE providers SET auth_blocked=1, question=? WHERE name=?', (q, job['provider']))
                    self.revert_task(task, job, 'provider %s auth failure; provider blocked (no attempt used)' % job['provider'])
                    self.terminal(job, 'auth_failed')
                return
            if (not job['counted'] and not self.setting('check_refund:%d' % job['id'])
                    and not self.conflict_build(task, job)):
                col = 'attempt' if job['kind'] == 'build' else 'review_attempt'
                with self.tx():
                    self.db.execute('UPDATE tasks SET %s=COALESCE(%s, 0)+1, updated_at=? WHERE id=?' % (col, col), (now(), task['id']))
                    self.job_upd(job['id'], counted=1)
                task = self.task(task['id'])
        if job['kind'] == 'build':
            self.finish_build(job, task, out)
        else:
            self.finish_review(job, task, out, jd)


    def conflict_build(self, task, job):
        conflict = task.get('conflict') or {}
        return job['kind'] == 'build' and conflict.get('state') == 'merging' and conflict.get('job') == job['id']

    def finish_build(self, job, task, out):
        jd = Path(job['job_dir'])
        counted = not self.conflict_build(task, job)
        schema_problem = None
        if out['kind'] == 'invalid_responses' and counted:
            schema_problem = ('Invalid build result: finding_responses is missing or malformed (%s). Edits remain '
                              'uncommitted in the build tree.' % out.get('error'))
            out = {'kind': 'ok', 'result': out['result']}
        if out['kind'] != 'ok':
            with self.tx(immediate=True):
                task = self.task(task['id'])
                if self.orphan_completion(job, task):
                    return
                self.fail_build(task, 'lost_job' if out['kind'] == 'lost' else 'model_error', out.get('error'), counted)
                self.terminal(job, 'finished')
            return
        res = out['result']
        with self.tx():
            self.record_lessons(task, 'build', res.get('lessons'))
        if res['status'] == 'blocked':
            with self.tx(immediate=True):
                task = self.task(task['id'])
                if self.orphan_completion(job, task):
                    return
                self.upd(task['id'], last_build_result=res)
                plan = self.auto_answer_plan(self.task(task['id']), res)
                self.block(task, self.worker_question_block(task, res), announce=False)
                if plan:
                    try:
                        self.answer(task['id'], accept_recommendation=True, add_owned=plan['paths'], automatic=plan)
                    except SupervisorError as e:
                        self.event(task['id'], 'automatic answer refused: %s' % e)
                        plan = None
                if not plan and self.task(task['id'])['state'] == 'blocked':
                    self.event(task['id'], 'UNBLOCK: worker question retained; notification follows reviewed decision memo')
                self.terminal(job, 'finished')
            return
        repair = read_json(jd / 'repair_context.json') if counted else None
        problem = schema_problem or (self.response_problem(repair, res) if repair else None)
        if problem:
            with self.tx(immediate=True):
                task = self.task(task['id'])
                if self.orphan_completion(job, task):
                    return
                self.upd(task['id'], last_build_result=res)
                self.invalid_build(task, job, problem)
                self.terminal(job, 'finished')
            return
        if repair and self.response_only(task, repair, res):
            return self.review_responses(job, task, repair, res)
        if self.declared_job(jd):
            write_json(jd / 'scope-extensions.json', res.get('scope_extensions') or [])
        ok, kind, detail, info = self.validate_and_commit(task, jd, job['id'])
        if kind == 'pending':
            return
        record = self.repair_record(task, job, repair, res, info) if ok and repair else None
        with self.tx(immediate=True):
            task = self.task(task['id'])
            if self.orphan_completion(job, task):
                return
            self.upd(task['id'], last_build_result=res)
            if not ok and kind == 'timeout':
                self.infra_failure(task, 'timeout', detail)
                return
            if not ok and kind == 'uncertain':
                self.block(task, 'Build tree state is uncertain; work preserved.', kind, detail)
            elif not ok and kind == 'base_broken':
                self.upd(task['id'], state='queued')
            elif not ok and kind == 'environment':
                blocked = self.add_failure(task, kind, detail, counted=False)
                if counted:
                    self.upd(task['id'], attempt=max(0, (task['attempt'] or 0) - 1))
                if not blocked:
                    self.upd(task['id'], state='queued')
            elif not ok and kind == 'undeclared_scope' and counted:
                self.invalid_build(task, job, detail, 'scope_extensions')
            elif not ok:
                self.fail_build(task, kind, detail, counted)
            else:
                if any(e.get('attribution') == 'flaky' for e in info['checks']):
                    self.refund_check_attempt({'kind': 'validate', 'job_id': job['id'], 'task_id': task['id']})
                fields = {}
                extensions = [e for e in info.get('extensions') or [] if e['path'] not in (task['owned_paths'] or [])]
                if extensions:
                    fields['owned_paths'] = list(task['owned_paths'] or []) + [e['path'] for e in extensions]
                    fields['scope_extensions'] = list(task.get('scope_extensions') or []) + [
                        dict(e, job=job['id'], at=now()) for e in extensions]
                if task.get('escalation') and task.get('findings'):
                    fields['escalation'] = dict(task['escalation'], last_findings=list(task['findings']))
                if not counted:
                    fields['conflict'] = dict(task['conflict'], state='resolved', sha=info['sha'], resolved_at=now())
                if record:
                    fields['repair'] = record
                self.upd(task['id'], state='review_pending', candidate_sha=info['sha'], reviewed_sha=None, approved_sha=None,
                         check_evidence=info['checks'], findings=[], review_attempt=0, cooldown_until=0, **fields)
                self.db.execute('DELETE FROM settings WHERE key=?', ('pending_scope_extensions:' + task['id'],))
                if record:
                    self.record_repair_events(task, record)
                if extensions:
                    self.event(task['id'], 'SCOPE EXTENDED by build job %d; owned paths now include: %s' % (
                        job['id'], '; '.join('%s (%s)' % (e['path'], clip(e['reason'], 300)) for e in extensions)))
                if not counted:
                    self.event(task['id'], 'conflict with main %s resolved in merge commit %s on top of candidate %s'
                               % (task['conflict']['main'][:12], info['sha'][:12], task['conflict']['candidate'][:12]))
                self.event(task['id'], 'candidate %s pinned; awaiting %s review' % (info['sha'], self.reviewer_for(task)))
            self.terminal(job, 'finished')

    def response_problem(self, repair, res):
        expected = list(repair.get('ids') or [])
        responses = res.get('finding_responses') or []
        ids = [r.get('id') for r in responses]
        problems = []
        for label, values in (('missing', [i for i in expected if i not in ids]),
                              ('unknown', [i for i in ids if i not in expected]),
                              ('duplicate', sorted({i for i in ids if ids.count(i) > 1})),
                              ('empty evidence', [r.get('id') for r in responses if not str(r.get('evidence') or '').strip()])):
            if values:
                problems.append('%s %s' % (label, ', '.join(str(v) for v in values)))
        if not problems:
            return None
        return ('Invalid build result: finding_responses must answer every listed finding id exactly once with nonempty '
                'evidence (%s). Edits remain uncommitted in the build tree.' % '; '.join(problems))

    def invalid_build(self, task, job, detail, field='finding_responses'):
        prev = self.db.execute("SELECT kind, note FROM jobs WHERE task_id=? AND id<? AND state='finished' "
                               "ORDER BY id DESC LIMIT 1", (task['id'], job['id'])).fetchone()
        retried = bool(prev) and prev['kind'] == 'build' and prev['note'] == 'invalid_build'
        self.upd(task['id'], attempt=max(0, (task['attempt'] or 0) - 1))
        if retried:
            self.job_upd(job['id'], note='invalid_build_repeat')
            return self.block(task, 'The builder returned invalid %s again after one uncounted retry. ' % field +
                              'Inspect the retained build tree and job output, then run `resume --task %s`.' % task['id'],
                              'invalid_build_repeat', detail)
        self.job_upd(job['id'], note='invalid_build')
        if not self.add_failure(task, 'invalid_build', detail, counted=False, repeat_check=False):
            self.upd(task['id'], state='queued')

    def response_only(self, task, repair, res):
        responses = res.get('finding_responses') or []
        cand, wt = task.get('candidate_sha'), task.get('build_worktree')
        if (not responses or any(r.get('action') == 'fixed' for r in responses) or task.get('split_plan')
                or self.pending_scope_extensions(task)):
            return False
        if not cand or cand != repair.get('previous') or not wt or not Path(wt).exists():
            return False
        try:
            return self.git(wt, 'rev-parse', 'HEAD').strip() == cand and not self.tree_status(wt).strip()
        except SupervisorError:
            return False

    def review_responses(self, job, task, repair, res):
        cand = task['candidate_sha']
        record = {'job': job['id'], 'from': cand, 'to': cand, 'lines': 0, 'limit': repair_limit(len(repair['ids'])),
                  'findings': len(repair['ids']), 'exceeded': False, 'at': now(),
                  'responses': [dict(r) for r in res.get('finding_responses') or []]}
        with self.tx(immediate=True):
            task = self.task(task['id'])
            if self.orphan_completion(job, task):
                return
            fields = {}
            if task.get('escalation') and task.get('findings'):
                fields['escalation'] = dict(task['escalation'], last_findings=list(task['findings']))
            self.upd(task['id'], state='review_pending', last_build_result=res, reviewed_sha=None, approved_sha=None,
                     findings=[], review_attempt=0, cooldown_until=0, repair=record, **fields)
            self.record_repair_events(task, record)
            self.event(task['id'], 'repair job %d changed no code and disputed every finding; candidate %s returns to %s '
                       'review for dispute rulings' % (job['id'], cand, self.reviewer_for(task)))
            self.terminal(job, 'finished')

    def repair_record(self, task, job, repair, res, info):
        previous, count = repair.get('previous'), len(repair.get('ids') or [])
        lines = None
        if previous:
            rc, out, _ = self.git(task['build_worktree'], 'diff', '--numstat', '--no-renames', previous, info['sha'], check=False)
            if rc == 0:
                lines = sum(int(n) for row in out.splitlines() for n in row.split('\t')[:2] if n.isdigit())
        limit = repair_limit(count)
        return {'job': job['id'], 'from': previous, 'to': info['sha'], 'lines': lines, 'limit': limit, 'findings': count,
                'exceeded': lines is not None and lines > limit, 'at': now(),
                'responses': [dict(r) for r in res.get('finding_responses') or []]}

    def record_repair_events(self, task, record):
        actions = {a: sum(r.get('action') == a for r in record['responses']) for a in FINDING_ACTIONS}
        lines = 'unknown' if record['lines'] is None else record['lines']
        self.event(task['id'], 'repair job %d answered %d findings (%s); changed %s lines relative to previous candidate %s'
                   % (record['job'], record['findings'], ', '.join('%d %s' % (n, a) for a, n in actions.items()),
                      lines, str(record['from'])[:12]))
        if record['exceeded']:
            self.event(task['id'], 'REPAIR SIZE: repair job %d changed %d lines relative to previous candidate %s, over the '
                       'limit of %d for %d findings' % (record['job'], record['lines'], str(record['from'])[:12],
                                                         record['limit'], record['findings']))

    def fail_build(self, task, kind, detail, counted=True):
        if self.add_failure(task, kind, detail, counted):
            return
        task = self.task(task['id'])
        conflict = task.get('conflict') or {}
        if not counted and conflict.get('state') == 'merging':
            failed = (conflict.get('failed') or 0) + 1
            self.upd(task['id'], conflict=dict(conflict, failed=failed))
            if failed >= self.cfg.max_attempts:
                return self.block(task, 'Conflict resolution of main %s failed %d times (last: %s); merge in progress and '
                                  'evidence preserved in %s.' % (conflict.get('main'), failed, kind, task['build_worktree']))
            return self.upd(task['id'], state='queued')
        if (task['attempt'] or 0) >= self.cfg.max_attempts:
            return self.block(task, 'Failed %d attempts (last: %s). Evidence preserved in %s. Needs a materially different approach.'
                              % (task['attempt'], kind, task['build_worktree']))
        self.upd(task['id'], state='queued')

    def parse_output(self, job, jd):

        pexit = read_json(jd / 'provider_exit.json') or {}
        rc = pexit.get('returncode')
        stdout = read_text(jd / 'stdout.log')
        stderr = read_text(jd / 'stderr.log', 20000)
        errors, result_obj = [], None
        if rc != 0:
            errors.append('provider exit code %s' % rc)
        if job['provider'] == 'codex':
            for line in stdout.splitlines():
                line = line.strip()
                if not line.startswith('{'):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get('type') in ('error', 'turn.failed'):
                    err_field = ev.get('error')
                    msg = err_field.get('message') if isinstance(err_field, dict) else (ev.get('message') or err_field)
                    errors.append('codex %s event: %s' % (ev.get('type'), msg))
            text = read_text(jd / 'result.json').strip()
            try:
                result_obj = json.loads(text)
            except ValueError:
                result_obj = None
                if not errors:
                    errors.append('codex final message is not JSON')
        else:
            obj = claude_result_event(stdout)
            if obj is None:
                errors.append('claude output has no terminal type=result event')
            else:
                if obj.get('is_error') is not False or obj.get('subtype') != 'success':
                    errors.append('claude is_error=%s subtype=%s: %s' % (obj.get('is_error'), obj.get('subtype'), str(obj.get('result'))[:2000]))
                result_obj = obj.get('structured_output')
                if result_obj is None and isinstance(obj.get('result'), str):
                    try:
                        result_obj = json.loads(obj['result'])
                    except ValueError:
                        result_obj = None
        if errors:
            blob = ' '.join(errors) + '\n' + stderr[-6000:]

            if RATE_RE.search(blob):
                return {'kind': 'rate_limit', 'error': clip(blob, 3000)}
            if AUTH_RE.search(blob):
                return {'kind': 'auth', 'error': clip(blob, 3000)}
            return {'kind': 'error', 'error': clip(blob, 6000)}
        schema = read_json(jd / 'schema.json') or (BUILD_SCHEMA if job['kind'] == 'build' else UNRECORDED_REVIEW_SCHEMA)
        try:
            validate_schema(result_obj, schema)
        except SchemaError as e:
            error = 'result failed schema validation: %s' % e
            if job['kind'] == 'build' and 'finding_responses' in schema.get('properties', {}):
                relaxed = dict(schema, required=[k for k in schema['required'] if k != 'finding_responses'],
                               properties=dict(schema['properties'], finding_responses={}))
                try:
                    validate_schema(result_obj, relaxed)
                except SchemaError:
                    pass
                else:
                    return {'kind': 'invalid_responses', 'error': error, 'result': result_obj}
            return {'kind': 'error', 'error': error}
        return {'kind': 'ok', 'result': result_obj}

    def tree_status(self, wt):
        return self.git(wt, 'status', '--porcelain=v1', '--untracked-files=all')

    def changed_paths(self, wt, base, merging=False, net=False):
        tracked = self.git(wt, 'diff', '--name-only', '--no-renames', '-z', base).split('\0')
        if not net:
            tracked += self.git(wt, 'diff', '--name-only', '--no-renames', '-z', *(() if merging else ('HEAD',))).split('\0')
        untracked = self.git(wt, 'ls-files', '--others', '--exclude-standard', '-z').split('\0')
        return sorted({p for p in tracked + untracked if p})

    def fingerprint(self, wt, paths):
        fp = {}
        for p in paths:
            full = Path(wt) / p
            try:
                fp[p] = hashlib.sha256(full.read_bytes()).hexdigest() if full.is_file() else ('dir' if full.exists() else 'deleted')
            except OSError:
                fp[p] = 'unreadable'
        return fp
