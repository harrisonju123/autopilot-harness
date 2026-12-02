class IntegrationMixin:
    def adopt_own_commit(self, task, wt, jd, job_id, expected, head):

        pre = read_json(jd / 'precommit.json')
        if not pre or pre.get('expected') != expected:
            return None
        rc, parent, _ = self.git(wt, 'rev-parse', '--verify', '--quiet', head + '^1', check=False)
        msg = self.git(wt, 'log', '-1', '--format=%B', head)
        if rc != 0 or parent.strip() != expected or ('Autopilot-Job: %d' % job_id) not in msg.splitlines():
            return None
        if pre.get('merge'):
            rc, other, _ = self.git(wt, 'rev-parse', '--verify', '--quiet', head + '^2', check=False)
            if rc != 0 or other.strip() != pre['merge']:
                return None
        base = task['base_sha']
        committed = sorted(p for p in self.git(wt, 'diff', '--name-only', '--no-renames', '-z', base, head).split('\0') if p)
        extensions = pre.get('extensions') or []
        if committed != sorted(pre['paths']) or path_violations(
                committed, list(task['owned_paths']) + [e['path'] for e in extensions], self.cfg.protected):
            return None
        if self.git(wt, 'diff', '--name-only', 'HEAD', '--', *committed).strip():
            return None
        self.event(task['id'], 'recovered supervisor commit %s for job %d after interruption' % (head, job_id))
        return {'sha': head, 'checks': pre['checks'], 'paths': committed, 'extensions': extensions}

    def declared_job(self, jd):
        return 'scope_extensions' in ((read_json(Path(jd) / 'schema.json') or {}).get('properties') or {})

    def validate_and_commit(self, task, jd, job_id):
        if task.get('split_plan'):
            try:
                plan = json.loads((Path(task['build_worktree']) / task['split_plan']['path']).read_text())
                self.validate_split(task, plan, self.tasks(), self.split_changed_paths(task))
            except (ValueError, OSError) as exc:
                return False, 'plan_validation', str(exc), None
        check = self.active_check(task['id'])
        if check and check['state'] == 'running':
            return False, 'pending', None, None
        wt = task['build_worktree']
        if not wt or not Path(wt).exists():
            return False, 'uncertain', 'build worktree missing: %s' % wt, None
        base = task['base_sha']
        expected = task['candidate_sha'] or base
        conflict = task.get('conflict') or {}
        merging = conflict.get('main') if conflict.get('state') == 'merging' and conflict.get('job') == job_id else None
        head = self.git(wt, 'rev-parse', 'HEAD').strip()
        if head != expected:
            adopted = self.adopt_own_commit(task, wt, jd, job_id, expected, head)
            if adopted:
                return True, None, None, adopted
            if merging:
                return False, 'uncertain', 'HEAD moved from candidate %s to %s during the conflict-resolution merge' % (expected, head), None
            if self.is_ancestor(wt, expected, head):
                self.git(wt, 'reset', '--soft', expected)
                self.event(task['id'], 'worker commits %s..%s converted back to uncommitted changes' % (expected[:12], head[:12]))
            else:
                return False, 'uncertain', 'HEAD %s is not a descendant of expected %s' % (head, expected), None
        if merging and (self.merge_head(wt) != merging or base != merging):
            return False, 'uncertain', 'conflict-resolution merge of main %s is no longer in progress (MERGE_HEAD %s, base %s)' % (
                merging, self.merge_head(wt), base), None
        if not read_json(jd / 'check-baseline.json'):
            try:
                if any(path_matches(journal.MEMORY, p) for p in task['owned_paths']):
                    memory_file = journal.safe_file(wt, journal.MEMORY)
                    if memory_file.exists():
                        journal.validate_memory(memory_file.read_text(), self.cfg.memory_max_lines)
                journal.prepare(self, task)
            except (OSError, ValueError) as exc:
                return False, 'memory_validation', str(exc), None
        baseline = read_json(jd / 'check-baseline.json')
        pending_scope = self.declared_job(jd) and bool(self.pending_scope_extensions(task))
        if not baseline or baseline.get('job') != job_id or baseline.get('expected') != expected:
            if not merging and not pending_scope and not self.tree_status(wt).strip():
                return False, 'empty_patch', 'no changes since %s' % expected, None
            paths = self.changed_paths(wt, base, merging=bool(merging))
            if not paths:
                return False, 'empty_patch', 'no changes relative to base %s' % base, None
            owned_check = self.changed_paths(wt, base, net=True) if merging else paths
            if self.declared_job(jd):
                extensions = read_json(jd / 'scope-extensions.json') or []
                bad, undeclared, accepted = self.declared_ownership_check(task, owned_check, wt, extensions)
            else:
                bad = path_violations(owned_check, task['owned_paths'], self.cfg.protected, wt)
                undeclared, accepted = [], []
            if bad:
                return False, 'ownership', 'disallowed changes:\n' + '\n'.join(bad), None
            if undeclared:
                return False, 'undeclared_scope', ('Invalid build result: changed files outside the owned paths are '
                                                   'missing from scope_extensions: %s. Edits remain uncommitted in the '
                                                   'build tree.' % ', '.join(undeclared)), None
            if merging:
                marked = [f for f in conflict.get('files') or []
                          if (Path(wt) / f).is_file() and CONFLICT_MARKER_RE.search((Path(wt) / f).read_text(errors='replace'))]
                if marked:
                    return False, 'unresolved_conflict', 'conflict markers remain in: %s' % ', '.join(marked), None
            why = self.required_check_violation(wt, base)
            if why:
                return False, 'required_check', why, None
            baseline = {'job': job_id, 'expected': expected, 'paths': paths, 'before': self.fingerprint(wt, paths),
                        'extensions': accepted}
            write_json(jd / 'check-baseline.json', baseline)
        paths = baseline['paths']
        accepted = baseline.get('extensions') or []
        result = self.run_checks(task, 'validate', 'job:%s' % job_id, wt, job_id=job_id)
        if result is None:
            return False, 'pending', None, None
        ok, evidence = result
        if not ok:
            if evidence and evidence[-1].get('timed_out'):
                return False, 'timeout', 'supervisor checks timed out: %s' % json.dumps(evidence[-1:], indent=1), None
            kind = evidence[-1].get('attribution') if evidence else None
            kind = kind or ('environment' if self.environment_failure(evidence) else 'checks_failed')
            return False, kind, json.dumps(evidence[-1:], indent=1), None
        if self.fingerprint(wt, paths) != baseline['before'] or self.changed_paths(wt, base, merging=bool(merging)) != paths:
            return False, 'checks_mutated', 'checks modified worker files or changed the path set', None
        if pending_scope and not merging and not self.tree_status(wt).strip():
            if self.git(wt, 'rev-parse', 'HEAD').strip() != expected:
                return False, 'uncertain', 'HEAD moved while checking pending scope declarations', None
            return True, None, None, {'sha': expected, 'checks': evidence, 'paths': paths, 'extensions': accepted}
        net = self.changed_paths(wt, base, net=True) if merging else paths
        precommit = {'expected': expected, 'paths': net, 'checks': evidence, 'at': now(), 'extensions': accepted}
        if merging:
            precommit['merge'] = merging
        write_json(jd / 'precommit.json', precommit)
        listfile = jd / 'commit-paths.txt'
        tracked = set(filter(None, self.git(wt, 'ls-files', '-z', '--', *paths).split('\0'))) if paths else set()
        stage = [p for p in paths if p in tracked or os.path.lexists(os.path.join(wt, p))]
        listfile.write_text('\0'.join(stage) + '\0')
        if stage:
            self.git(wt, 'add', '-A', '--pathspec-from-file=%s' % listfile, '--pathspec-file-nul')
        msgfile = jd / 'commit-message.txt'
        if merging:
            if self.git(wt, 'ls-files', '-u').strip():
                return False, 'uncertain', 'unmerged index entries remain after staging the resolution', None
            msgfile.write_text('%s: %s\n\nAutopilot conflict resolution: merge main %s into candidate %s (provider %s).\n\n'
                               'Autopilot-Job: %d\n' % (task['id'], task['title'], merging, expected, task['provider'], job_id))
        else:
            msgfile.write_text('%s: %s\n\nAutopilot candidate (attempt %s, provider %s).\n\nAutopilot-Job: %d\n'
                               % (task['id'], task['title'], task['attempt'], task['provider'], job_id))
        self.git(wt, 'commit', '--quiet', '--no-verify', '-F', str(msgfile))
        sha = self.git(wt, 'rev-parse', 'HEAD').strip()
        committed = sorted(p for p in self.git(wt, 'diff', '--name-only', '--no-renames', '-z', base, sha).split('\0') if p)
        if not committed or path_violations(committed, list(task['owned_paths']) + [e['path'] for e in accepted],
                                            self.cfg.protected):
            return False, 'uncertain', 'committed path set invalid: %s' % committed, None
        if merging:
            parents = self.git(wt, 'rev-list', '--parents', '-n', '1', sha).split()[1:]
            if parents != [expected, merging]:
                return False, 'uncertain', 'conflict-resolution commit %s has parents %s, expected %s and %s' % (
                    sha, parents, expected, merging), None
        return True, None, None, {'sha': sha, 'checks': evidence, 'paths': committed, 'extensions': accepted}


    def finish_review(self, job, task, out, jd):

        n = task['review_attempt'] or 0
        cand = job['candidate_sha']
        wt = job['worktree']
        problems = []
        if cand != task['candidate_sha']:
            problems.append('candidate changed during review (%s -> %s)' % (cand, task['candidate_sha']))
        try:
            head = self.git(wt, 'rev-parse', 'HEAD').strip()
            baseline = read_json(jd / 'baseline.json') or {}
            if head != cand:
                problems.append('review tree HEAD moved to %s' % head)
            if self.tree_status(wt) != baseline.get('status'):
                problems.append('reviewer modified the review worktree')
        except SupervisorError as e:
            problems.append('could not inspect review tree: %s' % e)
        res = out.get('result') if out['kind'] == 'ok' else None
        if out['kind'] != 'ok':
            problems.append('review job error: %s' % out.get('error'))
        elif res['reviewed_sha'].strip().lower() != cand:
            problems.append('review reported SHA %r, expected exactly %s' % (res['reviewed_sha'][:80], cand))
        context = read_json(jd / 'review_context.json') or self.review_context(task)
        verdict = res['verdict'] if res else None
        findings = list(res['findings']) if res else []
        punch, counts, demotions = None, None, []
        if res and not problems:
            failed = [c for c in res.get('checks') or [] if c.get('result') == 'fail']
            if verdict == 'approve' and failed:
                problems.append('review approved while reporting failed checks: %s'
                                % '; '.join('%s (%s)' % (c['command'], c['details'][:200]) for c in failed))
            try:
                verdict, findings, punch, counts, demotions = self.assess_review(task, job, res, context)
            except (ValueError, SupervisorError) as exc:
                problems.append(str(exc))
            human = human_verification_problem(task['acceptance'], res.get('human_verification') or [])
            if human:
                problems.append(human)
        with self.tx(immediate=True):
            task = self.task(task['id'])
            if self.orphan_completion(job, task):
                return
            if res is not None:
                effective = dict(res, verdict=verdict, findings=findings) if not problems else res
                self.upd(task['id'], last_review_result=effective)
                if not problems:
                    self.record_lessons(task, 'review', res.get('lessons'))
                    self.upd(task['id'], punch_list=punch, review_history=(task.get('review_history') or []) + [counts])
                    self.record_followups(task, cand, findings)
                    for message in demotions:
                        self.event(task['id'], message)
                    self.event(task['id'], 'review convergence: %d new, %d unresolved findings; %d total blocking/major findings'
                               % (counts['new'], counts['unresolved'], counts['total']))
            task = self.task(task['id'])
            self.job_upd(job['id'], decision=json.dumps({'verdict': 'invalid' if problems else verdict,
                                                         'findings': [] if problems else findings}))
            if problems:
                blocked = self.add_failure(task, 'invalid_review', '\n'.join(problems), counted=False)
                if not blocked:
                    if n >= self.cfg.max_attempts:
                        self.block(task, 'No valid independent review of %s after %d attempts.' % (cand, n))
                    else:
                        self.upd(task['id'], state='review_pending', review_worktree=None)
            elif verdict == 'approve':
                fields = {}
                if task.get('escalation'):
                    fields['escalation'] = dict(task['escalation'], last_findings=[])
                if (task.get('conflict') or {}).get('state') == 'resolved':
                    fields['conflict'] = dict(task['conflict'], state='approved', approved=cand, approved_at=now())
                self.upd(task['id'], state='approved', reviewed_sha=cand, approved_sha=cand, findings=findings,
                         integration_phase=None, approved_at=now(), merge_order_at=now(), **fields)
                self.record_followups(task, cand, findings)
                self.record_human_checks(task, job, cand, res.get('human_verification') or [])
                self.event(task['id'], '%s approved exact SHA %s' % (job['provider'], cand))
            else:
                self.upd(task['id'], reviewed_sha=cand, approved_sha=None, findings=findings, review_worktree=None)
                self.event(task['id'], '%s requested revisions on %s (%d findings)' % (job['provider'], cand, len(findings)))
                task = self.task(task['id'])
                revisions = [r for r in task['review_history'] if r['verdict'] == 'revise']
                contested = self.contested_findings(task)
                upheld = any(r.get('ruling') == 'upheld' for r in res.get('dispute_rulings') or [])
                if contested:
                    self.block(task, self.dispute_question(task, contested))
                elif counts['total'] > 10 or (not upheld and len(revisions) >= 2
                                              and revisions[-1]['new'] >= revisions[-2]['new']):
                    self.queue_split(task)
                elif (task['attempt'] or 0) >= self.cfg.max_attempts:
                    if not self.escalate(task):
                        self.block(task, 'Review requested revisions after %d build attempts; evidence preserved.' % task['attempt'])
                else:
                    self.upd(task['id'], state='queued')
            self.terminal(job, 'finished')
        self.guard_finish(task, wt, 'review of %s finished; retained for audit until candidate merges' % cand)


    def pushes_worker_secret(self, wt, base, sha):
        worker_secret_env(self.cfg.worker_secrets, self.cfg.secret_roots)
        if not WORKER_SECRET_VALUES:
            return False
        diff = self.git(wt, 'diff', '--no-color', '--no-ext-diff', '--no-renames', base, sha)
        added = '\n'.join(line[1:] for line in diff.splitlines() if line.startswith('+') and not line.startswith('+++'))
        return any(value in added for value in WORKER_SECRET_VALUES)

    def find_pr(self, branch):
        rc, out, err = self.gh('pr', 'list', '--repo', self.cfg.github_repo, '--head', branch, '--state', 'all',
                               '--json', 'number,state,headRefOid,url,baseRefName,isCrossRepository')
        if rc != 0:
            raise SupervisorError('gh pr list failed: %s' % clip(err or out, 1000))
        prs = [pr for pr in json.loads(out or '[]') if not pr.get('isCrossRepository')]
        for wanted in ('OPEN', 'MERGED', 'CLOSED'):
            for pr in sorted(prs, key=lambda p: -int(p['number'])):
                if pr.get('state') == wanted:
                    return pr
        return None

    def await_pr_head(self, branch, sha):
        pr = self.find_pr(branch)
        deadline = now() + self.cfg.pr_head_wait
        while pr and pr.get('state') == 'OPEN' and pr['headRefOid'] != sha and now() < deadline:
            time.sleep(self.cfg.pr_head_poll)
            pr = self.find_pr(branch)
        return pr

    def lease_record(self):
        try:
            lease = json.loads(self.setting('integration_lease') or 'null')
        except ValueError:
            lease = None
        return lease if isinstance(lease, dict) and lease.get('task') else None

    def active_lease(self):
        lease = self.integration_lease_status()
        return lease if lease and not lease['pause_reason'] else None

    @staticmethod
    def integration_lease_text(lease):
        return 'integration lease: %s; active %s/%s; paused %s; %s' % (
            lease['task'], duration_text(lease['active_seconds']), duration_text(lease['limit_seconds']),
            duration_text(lease['paused_seconds']),
            'paused: %s; other merges proceed' % lease['pause_reason'] if lease['pause_reason']
            else 'merge-ready; other merges wait')

    def integration_lease_status(self):
        lease = self.lease_record()
        if not lease:
            return None
        holder = self.task(lease['task'])
        lease = self.lease_snapshot(lease, holder)
        return lease if self.lease_holder_live(holder) and lease['active_seconds'] < lease['limit_seconds'] else None

    def lease_snapshot(self, lease, holder):
        lease = dict(lease)
        t = now()
        if 'accounted_at' not in lease:
            lease.update(active_seconds=max(0, t - lease['granted_at']), paused_seconds=0,
                         limit_seconds=lease['until'] - lease['granted_at'], accounted_at=t)
        elapsed = max(0, t - lease['accounted_at'])
        field = 'paused_seconds' if lease.get('pause_reason') else 'active_seconds'
        lease[field] += elapsed
        lease['accounted_at'] = max(t, lease['accounted_at'])
        lease['pause_reason'] = self.lease_pause_reason(holder) if self.lease_holder_live(holder) else 'task inactive'
        lease['until'] = None if lease['pause_reason'] else t + max(0, lease['limit_seconds'] - lease['active_seconds'])
        return lease

    def lease_pause_reason(self, holder):
        if holder['state'] not in ('approved', 'integrating'):
            return 'task %s' % holder['state']
        sha = holder['approved_sha']
        if not (sha and SHA_RE.match(sha) and sha == holder['candidate_sha'] == holder['reviewed_sha']):
            return 'exact-SHA approval pending'
        rev = holder['last_review_result'] or {}
        serious, failed = review_contradictions(rev)
        carried = {c.get('sha') for c in rev.get('carried_to') or []}
        if (rev.get('verdict') != 'approve' or serious or failed
                or ((rev.get('reviewed_sha') or '').strip().lower() != sha and sha not in carried)):
            return 'clean independent approval pending'
        if self.main_sync_pending(holder):
            return 'main sync pending'
        if not self.deps_done(holder):
            return 'dependencies pending'
        if self.paused():
            return 'supervisor paused'
        if (holder['cooldown_until'] or 0) > now():
            return 'waiting on retry'
        if now() - (holder['approved_at'] or holder['updated_at'] or 0) < self.cfg.integration_hold:
            return 'integration hold'
        check = self.active_check(holder['id'])
        if check:
            return '%s checks %s' % (check['kind'], 'running' if check['state'] == 'running' else 'pending acceptance')
        if holder['integration_phase'] not in ('checked', 'pr_open', 'merge_requested'):
            return 'passing integration check pending'
        return None

    @staticmethod
    def lease_holder_live(holder):
        if not holder or holder['hold_reason']:
            return False
        return holder['state'] in LEASE_STATES or holder['state'] in ('queued', 'building')

    def settle_integration_lease(self):
        if not self.lease_record():
            return
        with self.tx(immediate=True):
            previous = self.lease_record()
            if not previous:
                return
            holder = self.task(previous['task'])
            lease = self.lease_snapshot(previous, holder)
            if self.lease_holder_live(holder) and lease['active_seconds'] < lease['limit_seconds']:
                self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                                ('integration_lease', json.dumps(lease)))
                if previous.get('pause_reason') != lease['pause_reason']:
                    self.event(lease['task'], 'integration lease %s' % (
                        'paused (%s); other merges proceed' % lease['pause_reason'] if lease['pause_reason']
                        else 'resumed; merge-ready holder has priority'))
                return
            if holder and holder['state'] == 'done':
                reason = 'merged'
            elif self.lease_holder_live(holder):
                reason = 'expired after %d s active time; the task keeps carrying and needs two more rounds for a new lease' \
                    % lease['limit_seconds']
            else:
                reason = 'task %s' % ('held' if holder and holder['hold_reason'] else holder['state'] if holder else 'missing')
            self.end_integration_lease(lease['task'], reason)

    def end_integration_lease(self, tid, reason):
        with self.tx(immediate=True):
            lease = self.lease_record()
            if not lease or lease['task'] != tid:
                return
            self.db.execute('DELETE FROM settings WHERE key=?', ('integration_lease',))
            self.reset_integration_rounds(tid)
            self.event(tid, 'integration lease ended (%s); other merges resume' % reason)

    def grant_integration_lease(self, task, rounds):
        self.settle_integration_lease()
        with self.tx(immediate=True):
            lease = self.integration_lease_status()
            if lease:
                return lease
            task = self.task(task['id'])
            if not self.lease_holder_live(task) or not task['candidate_sha'] or not self.deps_done(task):
                return None
            granted = now()
            lease = self.lease_snapshot({'task': task['id'], 'granted_at': granted, 'rounds': rounds,
                                        'active_seconds': 0, 'paused_seconds': 0, 'accounted_at': granted,
                                        'limit_seconds': self.cfg.integration_lease}, task)
            self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)', ('integration_lease', json.dumps(lease)))
            self.event(task['id'], 'integration lease granted after %d rounds of main advancing: %d s active time; %s'
                       % (rounds, lease['limit_seconds'], lease['pause_reason'] or 'merge-ready holder has priority'))
            return lease

    def note_lease_wait(self, task, lease):
        marker = '%s:%s' % (lease['task'], lease['granted_at'])
        if self.setting('lease_wait:' + task['id']) != marker:
            with self.tx(immediate=True):
                self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)', ('lease_wait:' + task['id'], marker))
                self.event(task['id'], 'merge waits for the integration lease of %s (until %s); checks continue'
                           % (lease['task'], iso(lease['until'])))

    def lease_blocks(self, task):
        self.settle_integration_lease()
        lease = self.active_lease()
        if lease and lease['task'] != task['id'] and task['integration_phase'] != 'merge_requested':
            self.note_lease_wait(task, lease)
            return True
        return False

    def reset_integration_rounds(self, tid):
        key = 'integration_rounds:' + tid
        rounds = json.loads(self.setting(key) or '{}')
        self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)',
                        (key, json.dumps({'main': rounds.get('main'), 'count': 0})))
        self.db.execute('DELETE FROM settings WHERE key=?', ('lease_wait:' + tid,))
        self._commit()

    @staticmethod
    def approval_order_at(task):
        for field in ('merge_order_at', 'approved_at', 'updated_at'):
            if task.get(field) is not None:
                return task[field]
        return 0

    def merge_order(self):
        tasks = sorted(self.tasks("state IN ('approved','integrating') AND hold_reason IS NULL"),
                       key=lambda task: (self.approval_order_at(task), task['ord'], task['id']))
        lease = self.integration_lease_status()
        if lease:
            tasks = [self.task(lease['task'])] + [task for task in tasks if task['id'] != lease['task']]
        return tasks

    def main_sync_deferred(self, task, order=None):
        if task['state'] not in ('approved', 'integrating') or task['integration_phase'] == 'merge_requested':
            return False
        order = self.merge_order() if order is None else order
        front = order[:2 if self.integration_lease_status() else 1]
        return task['id'] not in {entry['id'] for entry in front}

    def integrate_one(self):
        self.settle_integration_lease()
        tasks = sorted(self.tasks("state IN ('approved','integrating') AND hold_reason IS NULL"),
                       key=lambda task: (self.approval_order_at(task), task['ord'], task['id']))
        for task in tasks:
            if self.main_sync_pending(task) or (self.main_sync_deferred(task)
                    and task['integration_phase'] not in ('checked', 'pr_open')):
                continue
            if ((task['cooldown_until'] or 0) > now() or
                    now() - (task['approved_at'] or task['updated_at'] or 0) < self.cfg.integration_hold):
                continue
            if task['integration_phase'] in ('checked', 'pr_open') and self.lease_blocks(task):
                continue
            check = self.active_check(task['id'])
            if not check and task['integration_phase'] != 'merge_requested' and self.check_dispatch_paused(task):
                continue
            if check and check['state'] == 'running':
                continue
            if (not check and task['integration_phase'] not in ('checked', 'pr_open', 'merge_requested')
                    and len(self.running_checks()) >= self.cfg.max_check_jobs
                    and self.docs_check_paths(task, 'integration', task['approved_sha']) is None):
                continue
            try:
                outcome = self.integrate(task)
            except (SupervisorError, OSError, ValueError, KeyError, TypeError) as e:
                with self.tx(immediate=True):
                    task = self.task(task['id'])
                    merging = task['integration_phase'] in ('checked', 'pr_open', 'merge_requested')
                    retry = self.integration_network_failure(str(e))
                    if merging and not retry:
                        self.end_integration_lease(task['id'], 'merge step failed: %s' % clip(str(e), 500))
                    if task['state'] != 'integrating' or task['hold_reason']:
                        return
                    lease = self.active_lease() if merging and retry else None
                    leased_retry = lease and lease['task'] == task['id']
                    n = (task['integration_attempt'] or 0) + (0 if retry else 1)
                    self.upd(task['id'], integration_attempt=n,
                             cooldown_until=0 if leased_retry else now() + self.cfg.infra_cooldown)
                    if self.add_failure(task, 'integration', str(e), counted=False, repeat_check=not (merging and retry)):
                        return
                    if n >= self.cfg.max_attempts and not (merging and retry):
                        self.block(task, block_question('integration', 'failed %d times; candidate %s preserved on %s.' % (n, task['approved_sha'], task['branch'])))
                return
            if outcome not in ('checking', 'waiting'):
                return

    @staticmethod
    def integration_network_failure(detail):
        return bool(NETWORK_RE.search(detail) or re.search(
            r'TLS handshake timeout|(?:gh .*failed|git (?:push|fetch) .*failed).*timed out after \d+(?:\.\d+)?s|'
            r'\bHTTP(?:/\d(?:\.\d)?)?\s*[: ]\s*(?:429|5\d\d)\b|'
            r'\b(?:API rate limit exceeded|secondary rate limit|abuse detection mechanism)\b', detail, re.I))

    def integration_current(self, task, allow_held=False):
        current = self.task(task['id'])
        return (current['state'] in ('approved', 'integrating') and (allow_held or not current['hold_reason'])
                and current['approved_sha'] == task['approved_sha'])

    def integration_step(self, task, phase=None):
        with self.tx(immediate=True):
            if not self.integration_current(task) or self.paused():
                return False
            if phase:
                self.upd(task['id'], integration_phase=phase)
            return True

    def integration_block(self, task, question):
        with self.tx(immediate=True):
            if self.integration_current(task):
                self.block(task, question)

    def integrate(self, task):
        if not self.claim_task(task, 'integrating'):
            return
        task = self.task(task['id'])
        sha = task['approved_sha']
        if not (sha and SHA_RE.match(sha) and sha == task['reviewed_sha'] == task['candidate_sha']):
            return self.integration_block(task, 'Approval does not match the pinned candidate; not integrating.')
        rev = task['last_review_result'] or {}
        serious, failed = review_contradictions(rev)
        carried = {c.get('sha') for c in rev.get('carried_to') or []}
        reviewed = (rev.get('reviewed_sha') or '').strip().lower()
        if rev.get('verdict') != 'approve' or (reviewed != sha and sha not in carried) or serious or failed:
            return self.integration_block(task, 'Stored review payload does not cleanly approve %s; not integrating.' % sha)
        branch, wt = task['branch'], task['build_worktree']
        pr = self.find_pr(branch)
        if not self.integration_current(task):
            return
        if pr and pr['state'] == 'MERGED':
            if pr['headRefOid'] == sha:
                return self.verify_and_done(task, pr)
            return self.integration_block(task, 'PR #%s for %s merged with head %s, not approved %s.' % (pr['number'], branch, pr['headRefOid'], sha))
        if pr and pr['state'] == 'CLOSED':
            return self.integration_block(task, 'PR #%s for %s was closed without merge; not reopening automatically.' % (pr['number'], branch))
        if self.paused():
            return
        main = self.fetch()
        if not self.integration_current(task):
            return
        if main != task['base_sha']:
            if task['integration_phase'] == 'merge_requested':
                return self.integration_block(task, 'Main advanced while a prior merge request has an uncertain outcome. '
                                              'Verify PR #%s before superseding this task; candidate and evidence kept.'
                                              % (pr['number'] if pr else '?'))
            if self.main_sync_deferred(task):
                return 'waiting'
            if self.git(wt, 'rev-parse', 'HEAD').strip() == task['candidate_sha']:
                row = self.active_check(task['id'])
                if row and row['state'] == 'finished' and row['kind'] == 'integration':
                    self.close_check(row, 'abandoned')
                    self.event(task['id'], 'integration check job %d not used: main advanced to %s before merge'
                               % (row['id'], main[:12]))
                self.refresh_build_base(task, main, background=True)
                return 'checking'
            return self.reconcile_stale(task, main)
        if self.git(wt, 'rev-parse', 'HEAD').strip() != sha:
            return self.integration_block(task, 'Build tree HEAD no longer equals approved %s.' % sha)
        if self.git(wt, 'status', '--porcelain', '--untracked-files=no').strip():
            return self.integration_block(task, 'Build tree has tracked modifications after approval.')
        rc, out, err = self.gh('repo', 'view', self.cfg.github_repo, '--json', 'isPrivate,visibility')
        if rc != 0:
            raise SupervisorError('gh repo view failed: %s' % clip(err or out, 1000))
        try:
            private = rc == 0 and json.loads(out).get('isPrivate') is True
        except ValueError:
            private = False
        if not private:
            raise SupervisorError('GitHub repo is not verified private; refusing to push')
        if task['integration_phase'] not in ('checked', 'pr_open', 'merge_requested'):
            result = self.integration_checks(task, sha)
            if result is None:
                return 'checking'
            ok, evidence = result
            timed_out = bool(evidence) and bool(evidence[-1].get('timed_out'))
            environment = not ok and not timed_out and self.environment_failure(evidence)
            with self.tx(immediate=True):
                if not self.integration_current(task):
                    return
                if timed_out:
                    self.infra_failure(task, 'timeout', 'integration checks timed out: %s' % json.dumps(evidence[-1:], indent=1))
                    return
                if not ok and evidence and evidence[-1].get('attribution') == 'base_broken':
                    return
                if environment:
                    self.add_failure(task, 'environment', json.dumps(evidence[-1:], indent=1), counted=False)
                    return
                if not ok:
                    self.reset_integration_rounds(task['id'])
                    if self.add_failure(task, 'integration_checks', json.dumps(evidence[-1:], indent=1), counted=False):
                        return
                    self.upd(task['id'], state='queued', approved_sha=None, findings=[{'severity': 'blocking', 'file': '',
                             'detail': 'Supervisor integration checks failed on approved candidate: %s' % json.dumps(evidence[-1:])[:3000]}])
                    return
                self.upd(task['id'], integration_phase='checked', check_evidence=evidence)
                task = self.task(task['id'])
        if self.lease_blocks(task):
            return 'waiting'
        evidence = task['check_evidence'] or []
        if not self.integration_step(task):
            return
        if self.pushes_worker_secret(wt, task['base_sha'], sha):
            return self.integration_block(task, 'Candidate %s adds a configured worker secret value; not pushing.' % sha[:12])
        self.git(wt, 'push', '--quiet', self.cfg.remote, '%s:refs/heads/%s' % (sha, branch))
        if not pr:
            body = self.state_dir / 'integration' / ('%s-%s-body.md' % (task['id'], sha[:12]))
            body.write_text(self.pr_body(task, evidence))
            if not self.integration_step(task):
                return
            rc, out, err = self.gh('pr', 'create', '--repo', self.cfg.github_repo, '--base', self.cfg.base_branch,
                                   '--head', branch, '--title', '%s: %s' % (task['id'], task['title']),
                                   '--body-file', str(body))
            if rc != 0:
                raise SupervisorError('gh pr create failed: %s' % clip(err or out, 1000))
            pr = self.find_pr(branch)
        elif pr['headRefOid'] != sha:
            pr = self.await_pr_head(branch, sha)
        with self.tx(immediate=True):
            if not self.integration_current(task):
                return
            if not pr or pr['state'] != 'OPEN':
                raise SupervisorError('PR for %s not found open after create' % branch)
            phase = 'merge_requested' if task['integration_phase'] == 'merge_requested' else 'pr_open'
            self.upd(task['id'], pr_number=int(pr['number']), pr_url=pr.get('url'), integration_phase=phase)
            if pr['headRefOid'] != sha:
                raise SupervisorError('PR #%s head %s != approved %s (will retry)' % (pr['number'], pr['headRefOid'], sha))
        if self.fetch() != task['base_sha']:
            self.event(task['id'], 'main advanced just before merge; will reconcile next tick')
            return
        if not self.integration_step(task, 'merge_requested'):
            return
        rc, out, err = self.gh('pr', 'merge', str(pr['number']), '--repo', self.cfg.github_repo, '--merge',
                               '--match-head-commit', sha)
        if rc != 0:
            again = self.find_pr(branch)
            if not (again and again['state'] == 'MERGED' and again['headRefOid'] == sha):
                if again and again['state'] == 'OPEN' and again['headRefOid'] == sha:
                    self.integration_step(task, 'pr_open')
                raise SupervisorError('gh pr merge failed: %s' % clip(err or out, 1000))
        self.verify_and_done(task, pr)

    def integration_checks(self, task, sha):
        return self.run_checks(task, 'integration', sha, setup=lambda: self.integration_tree(task, sha))

    def integration_tree(self, task, sha):
        it, branch = self.new_tree(task, 'i')
        try:
            self.git(it, 'checkout', '--quiet', '-B', branch, sha)
            if self.git(it, 'rev-parse', 'HEAD').strip() == sha:
                self.prepare_private_data(it, task)
                return it, None
        except BaseException:
            self.guard_finish(self.task(task['id']), it, 'integration checks for %s could not start' % sha)
            raise
        self.guard_finish(self.task(task['id']), it, 'integration checks for %s could not start' % sha)
        return it, [{'command': 'checkout', 'rc': 1, 'tail': 'integration tree not at %s' % sha}]

    def verify_and_done(self, task, pr):
        sha = task['approved_sha']
        rc, out, err = self.gh('pr', 'view', str(pr['number']), '--repo', self.cfg.github_repo,
                               '--json', 'state,headRefOid,mergeCommit,baseRefName,url')
        if rc != 0:
            raise SupervisorError('gh pr view failed: %s' % clip(err or out, 1000))
        view = json.loads(out)
        if view.get('state') != 'MERGED' or view.get('headRefOid') != sha or view.get('baseRefName') != self.cfg.base_branch:
            raise SupervisorError('PR #%s not verified merged at %s: %s' % (pr['number'], sha, clip(out, 500)))
        self.fetch()
        main_ref = '%s/%s' % (self.cfg.remote, self.cfg.base_branch)
        if not self.is_ancestor(self.cfg.repo, sha, main_ref):
            raise SupervisorError('approved %s is not an ancestor of %s after merge' % (sha, main_ref))
        merge = (view.get('mergeCommit') or {}).get('oid')
        with self.tx(immediate=True):
            if not self.integration_current(task):
                return
            task = self.task(task['id'])
            fields = {}
            if task.get('escalation'):
                fields['escalation'] = dict(task['escalation'], outcome='merged', outcome_at=now())
            self.upd(task['id'], state='done', merged_sha=merge, pr_number=int(pr['number']), pr_url=view.get('url'),
                     integration_phase='merged', question=None, **fields)
            self.reset_integration_rounds(task['id'])
            self.event(task['id'], supervisor_event('done', 'PR #%s merged %s (merge %s)' % (pr['number'], sha, merge)))
        task = self.task(task['id'])
        self.guard_finish(self.task(task['id']), task['build_worktree'], 'PR #%s merged at %s' % (pr['number'], sha))
        for r in list(self.task(task['id'])['retained'] or []):
            if r['path'] != task['build_worktree']:
                self.guard_finish(self.task(task['id']), r['path'], 'task %s merged via PR #%s; reviewed candidate %s'
                                  % (task['id'], pr['number'], sha))
        self.sweep_private_tasks()

    def approval_survives(self, task, wt, main, new):
        old_base, old_cand = task['base_sha'], task['approved_sha']
        if not (old_cand and SHA_RE.match(old_cand) and old_base):
            return False
        before = self.git(wt, 'diff', '--binary', '--no-renames', old_base, old_cand)
        after = self.git(wt, 'diff', '--binary', '--no-renames', main, new)
        if not before or before != after:
            return False
        moved = [p for p in self.git(wt, 'diff', '--name-only', '--no-renames', '-z', old_base, main).split('\0') if p]
        owned = task['owned_paths'] or []
        return not any(path_matches(p, o) for p in moved for o in owned)

    def merge_head(self, wt):
        rc, out, _ = self.git(wt, 'rev-parse', '-q', '--verify', 'MERGE_HEAD', check=False)
        return out.strip() if rc == 0 else None

    def unmerged_paths(self, wt):
        return sorted({p for p in self.git(wt, 'diff', '--name-only', '--diff-filter=U', '-z').split('\0') if p})

    def unfinished_git_state(self, wt):
        problems = []
        if self.merge_head(wt):
            problems.append('MERGE_HEAD present')
        if self.git(wt, 'ls-files', '-u').strip():
            problems.append('unmerged index entries')
        if self.git(wt, 'status', '--porcelain', '--untracked-files=no').strip():
            problems.append('tracked modifications')
        return problems

    def count_integration_round(self, task, main):
        with self.tx(immediate=True):
            try:
                rounds = json.loads(self.setting('integration_rounds:' + task['id']) or '{}')
            except ValueError:
                rounds = {}
            if rounds.get('main') != main:
                rounds = {'main': main, 'count': int(rounds.get('count') or 0) + 1}
                self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)',
                                ('integration_rounds:' + task['id'], json.dumps(rounds)))
            return rounds['count']

    def reconcile_stale(self, task, main):
        with self.tx(immediate=True):
            if not self.integration_current(task, allow_held=True):
                return
            self.upd(task['id'], integration_phase=None)
            task = self.task(task['id'])
        n = (task['integration_attempt'] or 0) + 1
        self.settle_integration_lease()
        rounds = self.count_integration_round(task, main)
        if rounds >= 2:
            self.grant_integration_lease(task, rounds)
        wt = task['build_worktree']
        ref = '%s/%s' % (self.cfg.remote, self.cfg.base_branch)
        rc, out, err = self.git(wt, 'merge', '--no-ff', '--no-edit', ref, check=False)
        if rc != 0:
            return self.queue_conflict_resolution(task, main, n, clip(err or out, 1500))
        new = self.git(wt, 'rev-parse', 'HEAD').strip()
        paths = sorted(p for p in self.git(wt, 'diff', '--name-only', '--no-renames', '-z', main, new).split('\0') if p)
        bad = path_violations(paths, task['owned_paths'], self.cfg.protected) if paths else ['empty after merge']
        if bad:
            return self.finish_carry(task, main, new, bad, False, [])
        result = self.run_checks(task, 'carry', '%s:%s' % (main, new), wt)
        if result is None:
            return 'checking'
        return self.finish_carry(task, main, new, bad, *result)

    def queue_conflict_resolution(self, task, main, n, detail):
        wt, sha = task['build_worktree'], task['approved_sha']
        files = self.unmerged_paths(wt)
        self.git(wt, 'merge', '--abort', check=False)
        left = self.unfinished_git_state(wt)
        head = self.git(wt, 'rev-parse', 'HEAD').strip()
        if left or head != sha:
            return self.integration_block(task, 'Aborting the merge of main %s left the build tree at %s with %s; '
                                          'candidate %s and tree preserved for inspection.'
                                          % (main, head, ', '.join(left) or 'a moved HEAD', sha))
        if not files:
            raise SupervisorError('merging main %s into %s failed without conflicted files: %s' % (main, sha, detail))
        with self.tx(immediate=True):
            if not self.integration_current(task, allow_held=True):
                return
            conflict = {'state': 'pending', 'detected_main': main, 'main': main, 'files': files, 'candidate': sha,
                        'base': task['base_sha'], 'round': n, 'at': now(), 'failed': 0}
            self.upd(task['id'], state='queued', integration_attempt=n, integration_phase=None, reviewed_sha=None,
                     approved_sha=None, findings=[], cooldown_until=0, conflict=conflict)
            self.event(task['id'], 'merge conflict with main %s in %d files: %s; conflict-resolution build queued in %s '
                       '(candidate %s and branch %s kept; build attempts unchanged)'
                       % (main[:12], len(files), file_list_json(files), wt, sha[:12], task['branch']))
            if n > self.cfg.max_attempts:
                self.block(self.task(task['id']), 'Integration hit %d conflict rounds; candidate %s preserved.' % (n, sha))

    def finish_carry(self, task, main, new, bad, ok, evidence):
        wt = task['build_worktree']
        n = (task['integration_attempt'] or 0) + 1
        if not ok and evidence and evidence[-1].get('timed_out'):
            with self.tx(immediate=True):
                if self.integration_current(task, allow_held=True):
                    self.infra_failure(task, 'timeout', 'checks after merging main %s timed out: %s'
                                       % (main, json.dumps(evidence[-1:], indent=1)))
            return
        if not ok and evidence and evidence[-1].get('attribution') == 'base_broken':
            return
        survives = not bad and ok and self.approval_survives(task, wt, main, new)
        with self.tx(immediate=True):
            if not self.integration_current(task, allow_held=True):
                return
            if survives:
                rev = dict(task['last_review_result'] or {})
                old = task['approved_sha']
                rev['carried_to'] = list(rev.get('carried_to') or []) + [{'sha': new, 'base': main, 'from': old, 'at': iso(now())}]
                self.upd(task['id'], state='approved', approved_at=now(), base_sha=main, candidate_sha=new, reviewed_sha=new, approved_sha=new,
                         check_evidence=evidence, last_review_result=rev, integration_phase=None,
                         merge_order_at=self.approval_order_at(task))
                self.event(task['id'], 'main advanced to %s; task diff unchanged and owned paths untouched; approval of %s '
                           'carried to %s after checks passed' % (main, old[:12], new[:12]))
                return
            common = dict(base_sha=main, candidate_sha=new, reviewed_sha=None, approved_sha=None, review_attempt=0,
                          check_evidence=evidence)
            if bad or not ok:
                self.reset_integration_rounds(task['id'])
                detail = '\n'.join(bad) if bad else json.dumps(evidence[-1:])
                self.upd(task['id'], state='queued', integration_attempt=n,
                         findings=[{'severity': 'blocking', 'file': '', 'detail':
                         'After merging new main %s the candidate fails validation: %s' % (main, detail[:3000])}], **common)
                if self.add_failure(self.task(task['id']), 'stale_merge_checks', detail, counted=False):
                    return
                if n > self.cfg.max_attempts:
                    self.block(self.task(task['id']), 'Integration hit %d failed carry rounds; candidate %s preserved.' % (n, new))
                return
            self.upd(task['id'], state='review_pending', **common)
            self.event(task['id'], 'main advanced to %s; merged into new candidate %s; approval NOT reused, re-review required' % (main, new))

    def pr_body(self, task, evidence):
        rev = task['last_review_result'] or {}
        build = task['last_build_result'] or {}
        lines = ['Autopilot integration for %s: %s' % (task['id'], task['title']), '',
                 '- Base: `%s`' % task['base_sha'], '- Candidate (reviewed, approved): `%s`' % task['approved_sha'],
                 '- Builder: %s; reviewer: %s' % (task['provider'], self.reviewer_for(task))]
        if task.get('escalation'):
            e = task['escalation']
            lines.append('- Escalated from %s to %s after %s rejected builds' % (e.get('from'), e.get('to'), e.get('after')))
        conflict = task.get('conflict') or {}
        if conflict.get('sha'):
            lines.append('- Conflict with main `%s` in %s resolved in merge commit `%s` on top of approved `%s`; re-reviewed'
                         % (conflict.get('main'), ', '.join(conflict.get('files') or []), conflict['sha'], conflict.get('candidate')))
        for c in rev.get('carried_to') or []:
            lines.append('- Approval of `%s` carried to `%s`: the task diff is byte-identical on new main and main did not '
                         'touch owned paths; checks were rerun' % (c.get('from'), c.get('sha')))
        lines += ['',
                 '## Acceptance criteria'] + ['- %s' % a for a in task['acceptance']]
        lines += ['', '## Supervisor checks'] + ['- `%s` rc=%s' % (e['command'], e['rc']) for e in evidence]
        lines += ['', '## Review summary', redact(rev.get('summary', ''))[:6000], '',
                  '## Builder summary (self-reported)', redact(build.get('summary', ''))[:6000], '', '## Limitations']
        lines += ['- %s' % redact(x)[:1000] for x in build.get('limitations', [])] or ['- none reported']
        return redact('\n'.join(lines) + '\n')
