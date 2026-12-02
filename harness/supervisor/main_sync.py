class MainSyncMixin:
    def refresh_ownership_check(self, task, paths, wt):
        if not self.declared_ownership(task):
            return path_violations(paths, task['owned_paths'], self.cfg.protected, wt), []
        extensions = [{'path': p, 'reason': 'pending build declaration'} for p in paths]
        bad, _, accepted = self.declared_ownership_check(task, paths, wt, extensions)
        return bad, [e['path'] for e in accepted]

    def pending_scope_extensions(self, task):
        return json.loads(self.setting('pending_scope_extensions:' + task['id']) or '[]')

    def refresh_build_base(self, task, main, background=False):
        wt = task['build_worktree']
        key = 'build_refresh:' + task['id']
        try:
            operation = self.build_git_operation(wt)
            if operation:
                raise SupervisorError('unfinished git operation %s; tree preserved' % operation)
            if self.refresh_hidden_index(wt):
                raise SupervisorError('hidden index flags; tree preserved')
            intent = json.loads(self.setting(key) or 'null')
            if intent and intent.get('continuous'):
                return False
            head = self.git(wt, 'rev-parse', 'HEAD').strip()
            merge_head = self.refresh_merge_head(wt)
            if intent:
                if (intent['base'], intent['candidate'], intent['worktree']) != (
                        task['base_sha'], task['candidate_sha'], wt):
                    raise SupervisorError('repair refresh intent does not match task; evidence retained')
                if head == intent.get('commit'):
                    self.record_build_refresh(task, intent, main)
                    task = self.task(task['id'])
                elif head == intent['head']:
                    if merge_head:
                        if merge_head != intent['main']:
                            raise SupervisorError('interrupted repair has an unexpected merge parent')
                        if self.abort_build_refresh(task, intent) and main == intent['main']:
                            return True
                    elif (not self.git(wt, 'ls-files', '-u').strip()
                          and not self.git(wt, 'diff', '--cached', '--name-only', 'HEAD').strip()
                          and self.refresh_working_matches(wt, intent)):
                        self.set_setting(key, '')
                        conflicts = json.loads(self.setting('refresh_conflicts:' + task['id']) or 'null')
                        if conflicts and conflicts['main'] == main:
                            return True
                    else:
                        raise SupervisorError('interrupted repair refresh has uncommitted work; tree preserved')
                else:
                    raise SupervisorError('repair refresh HEAD differs from durable intent; tree preserved')
            elif merge_head:
                raise SupervisorError('unfinished merge without supervisor refresh intent; tree preserved')
            if self.git(wt, 'ls-files', '-u').strip():
                raise SupervisorError('unmerged index entries; tree preserved')
            self.db.execute('DELETE FROM settings WHERE key IN (?,?)',
                            ('refresh_conflicts:' + task['id'], 'refresh_deferred:' + task['id']))
            self._commit()
            if main == task['base_sha']:
                return True
            if not self.is_ancestor(wt, task['base_sha'], main):
                raise SupervisorError('fetched main is not a descendant of the repair base; tree preserved')
            head = self.git(wt, 'rev-parse', 'HEAD').strip()
            if not self.is_ancestor(wt, task['candidate_sha'] or task['base_sha'], head):
                raise SupervisorError('repair HEAD is not a descendant of its candidate; tree preserved')
            paths = [p for p in self.git(wt, 'diff', '--name-only', '--no-renames', '-z', task['base_sha'], head).split('\0') if p]
            bad, _ = self.refresh_ownership_check(task, paths, wt)
            if bad:
                raise SupervisorError('repair changes violate ownership before refresh: ' + ', '.join(bad))
            if self.is_ancestor(wt, main, head):
                raise SupervisorError('unrecorded main merge in repair HEAD; baseline preserved for inspection')
            if self.git(wt, 'diff', '--cached', '--name-only', 'HEAD').strip():
                self.defer_build_refresh(task, main, 'index differs from HEAD; staged and unstaged edits retained. '
                                         'The supervisor will retry the refresh before the next repair.')
                if background:
                    self.main_sync_inspection(task, 'Build must start on current main %s; refresh deferred with worker edits preserved. '
                                              'Resolve the retained index, then resume.' % main)
                    return False
                return True
            if background and len(self.running_checks()) >= self.cfg.max_check_jobs:
                return False
            if background and self.db.execute("SELECT 1 FROM checks WHERE task_id=? AND state IN ('running','finished')",
                                              (task['id'],)).fetchone():
                return False
            intent = {'worktree': wt, 'base': task['base_sha'], 'candidate': task['candidate_sha'],
                      'head': head, 'main': main, 'working': self.refresh_working_state(wt)}
            if background:
                if (task['state'] in ('review_pending', 'approved', 'integrating')
                        and intent['working'] != {'diff': '', 'untracked': {}}):
                    raise SupervisorError('review candidate has uncommitted working changes; evidence retained')
                intent.update(continuous=True, task={k: task[k] for k in (
                    'state', 'base_sha', 'approved_sha', 'approved_at', 'last_review_result', 'owned_paths')},
                    changed=self.changed_paths(wt, task['base_sha']))
            self.set_setting(key, json.dumps(intent))
            if background:
                command = [self.cfg.git, '-c', 'core.hooksPath=/dev/null', 'merge', '--no-ff', '--no-commit',
                           '--no-autostash', '--no-overwrite-ignore', main]
                if self.start_check(task, 'main_sync', main, wt, [command]) is None:
                    self.set_setting(key, '')
                return False
            rc, out, err = self.git(wt, 'merge', '--no-ff', '--no-commit', '--no-autostash',
                                    '--no-overwrite-ignore', main, check=False)
            if rc != 0:
                if self.refresh_merge_head(wt) == main:
                    if self.abort_build_refresh(task, intent):
                        return True
                elif (intent['working'] != {'diff': '', 'untracked': {}}
                      and self.git(wt, 'rev-parse', 'HEAD').strip() == head
                      and not self.git(wt, 'ls-files', '-u').strip()
                      and not self.git(wt, 'diff', '--cached', '--name-only', 'HEAD').strip()
                      and self.refresh_working_matches(wt, intent)):
                    return self.defer_build_refresh(task, main, 'merge refused with worker edits intact: ' + clip(err or out, 1500))
                raise SupervisorError('repair base merge failed; evidence retained: ' + clip(err or out, 1500))
            intent['tree'] = self.git(wt, 'write-tree').strip()
            intent['commit'] = self.git(wt, 'commit-tree', intent['tree'], '-p', head, '-p', main,
                                        '-m', 'Autopilot supervisor: refresh repair base for %s' % task['id']).strip()
            self.set_setting(key, json.dumps(intent))
            self.git(wt, 'update-ref', 'HEAD', intent['commit'], head)
            self.record_build_refresh(task, intent, main)
            return True
        except (SupervisorError, ValueError, KeyError, OSError) as e:
            question = 'Repair base refresh needs inspection: %s. Resolve the retained state, then resume this task.' % e
            if background:
                self.main_sync_inspection(self.task(task['id']), question)
            else:
                self.block(self.task(task['id']), question)
            return False

    def tree_distances(self):
        trees = []
        ref = '%s/%s' % (self.cfg.remote, self.cfg.base_branch)
        for task in self.tasks("state NOT IN ('done','superseded') AND build_worktree IS NOT NULL"):
            entry = {'task': task['id'], 'worktree': task['build_worktree'], 'behind_main': None}
            try:
                entry['behind_main'] = int(self.git(task['build_worktree'], 'rev-list', '--count', 'HEAD..' + ref).strip())
            except (SupervisorError, OSError, ValueError) as e:
                entry['error'] = clip(str(e), 300)
            trees.append(entry)
        return trees

    def sync_task_trees(self):
        busy = {j['task_id'] for j in self.live_jobs()}
        ref = '%s/%s' % (self.cfg.remote, self.cfg.base_branch)
        rc, out, _ = self.git(self.cfg.repo, 'rev-parse', '--verify', ref, check=False)
        if rc:
            return
        main = out.strip()
        for task in self.tasks("state IN ('queued','review_pending','blocked','approved','integrating') "
                               "AND build_worktree IS NOT NULL AND base_sha IS NOT NULL"):
            if self.main_sync_deferred(task) and not self.main_sync_pending(task):
                continue
            row = self.active_check(task['id'])
            if (row and row['state'] == 'finished' and row['kind'] == 'integration' and task['base_sha'] != main
                    and task['state'] in ('approved', 'integrating')
                    and task['id'] not in busy and task['integration_phase'] != 'merge_requested'):
                self.close_check(row, 'abandoned')
                self.event(task['id'], 'integration check job %d not used: main advanced to %s before merge'
                           % (row['id'], main[:12]))
                row = None
            if (task['id'] in busy or row or task['integration_phase'] == 'merge_requested'
                    or self.check_dispatch_paused(task)
                    or (task['state'] == 'blocked' and self.setting('main_sync_error:' + task['id']))
                    or (task.get('conflict') or {}).get('state') in ('pending', 'merging')):
                continue
            try:
                intent = json.loads(self.setting('build_refresh:' + task['id']) or 'null')
                if intent and intent.get('continuous'):
                    self.finish_main_sync(task, intent)
                elif task['base_sha'] != main and len(self.running_checks()) < self.cfg.max_check_jobs:
                    if (task['state'] == 'integrating' and
                            self.git(task['build_worktree'], 'rev-parse', 'HEAD').strip() != task['candidate_sha']):
                        continue
                    wt = task.get('build_worktree')
                    if wt and task['state'] not in ('review_pending', 'approved', 'integrating') and task.get('base_sha'):
                        dirty = set(filter(None, self.git(wt, 'diff', '--name-only', 'HEAD').split('\n')))
                        if dirty & set(filter(None, self.git(wt, 'diff', '--name-only', task['base_sha'], main).split('\n'))):
                            continue
                    self.refresh_build_base(task, main, background=True)
            except (SupervisorError, ValueError, KeyError, OSError, TypeError, AttributeError) as e:
                self.main_sync_inspection(self.task(task['id']), 'Continuous main sync needs inspection: %s; evidence retained.' % e)

    def finish_main_sync(self, task, intent, result=None):
        wt, main = task['build_worktree'], intent['main']
        key = 'build_refresh:' + task['id']
        try:
            if (wt, task['base_sha'], task['candidate_sha']) != (intent['worktree'], intent['base'], intent['candidate']):
                raise SupervisorError('continuous sync task context changed; evidence retained')
            head = self.git(wt, 'rev-parse', 'HEAD').strip()
            if not intent.get('commit'):
                if head != intent['head']:
                    raise SupervisorError('continuous sync HEAD changed without a recorded commit')
                if self.unmerged_paths(wt):
                    files = self.unmerged_paths(wt)
                    self.abort_build_refresh(task, intent)
                    with self.tx(immediate=True):
                        current = self.task(task['id'])
                        n = (current['integration_attempt'] or 0) + 1
                        fields = dict(candidate_sha=head, reviewed_sha=None, approved_sha=None, approved_at=None,
                                      integration_phase=None, integration_attempt=n, conflict={
                            'state': 'pending', 'detected_main': main, 'main': main, 'files': files, 'candidate': head,
                            'base': intent['base'], 'round': n, 'at': now(), 'failed': 0})
                        if current['state'] == intent['task']['state'] and current['state'] != 'blocked':
                            fields.update(state='queued', cooldown_until=0, question=None)
                        self.upd(task['id'], **fields)
                        self.db.execute('DELETE FROM settings WHERE key=?', ('main_sync_error:' + task['id'],))
                        self.count_main_sync_round(self.task(task['id']), intent['task'], main)
                        self.event(task['id'], 'continuous main sync conflict with %s in %s; %s' % (
                            main[:12], file_list_json(files), 'repair awaits unblock' if current['state'] == 'blocked'
                            else 'immediate repair queued'))
                        if n > self.cfg.max_attempts and current['state'] != 'blocked':
                            self.block(self.task(task['id']), 'Continuous main sync hit %d conflict rounds; candidate %s preserved.'
                                       % (n, head))
                    return
                if self.refresh_merge_head(wt) != main:
                    if (not self.refresh_merge_head(wt) and not self.git(wt, 'diff', '--cached', '--name-only', 'HEAD').strip()
                            and self.refresh_working_matches(wt, intent)):
                        raise SupervisorError('continuous merge did not complete; worker edits preserved')
                    raise SupervisorError('continuous sync has an unexpected merge state')
                intent['tree'] = self.git(wt, 'write-tree').strip()
                intent['commit'] = self.git(wt, 'commit-tree', intent['tree'], '-p', head, '-p', main,
                    '-m', 'Autopilot supervisor: sync main for %s' % task['id']).strip()
                self.set_setting(key, json.dumps(intent))
            if head == intent['head']:
                self.git(wt, 'update-ref', 'HEAD', intent['commit'], head)
            elif head != intent['commit']:
                raise SupervisorError('continuous sync commit differs from recorded intent')
            if self.refresh_merge_head(wt) == main:
                self.git(wt, 'merge', '--quit')
            if intent['task']['state'] in ('approved', 'integrating', 'review_pending') and result is None:
                result = self.skip_docs_checks(task, 'main_sync_checks', intent['commit'], wt)
                if result is None:
                    if len(self.running_checks()) < self.cfg.max_check_jobs:
                        self.start_check(task, 'main_sync_checks', intent['commit'], wt, self.check_commands(wt))
                    return
            if result and not result[0] and result[1] and result[1][-1].get('attribution') == 'base_broken':
                return
            self.record_build_refresh(task, intent, main, result)
        except (SupervisorError, ValueError, KeyError, OSError) as e:
            intent['inspection'] = True
            self.set_setting(key, json.dumps(intent))
            self.main_sync_inspection(self.task(task['id']), 'Continuous main sync needs inspection: %s; evidence retained.' % e)

    def main_sync_inspection(self, task, question):
        self.set_setting('main_sync_error:' + task['id'], question)
        if task['state'] != 'blocked' or task['question'] != question:
            self.block(task, question)

    def resume_main_sync(self, task):
        key = 'build_refresh:' + task['id']
        intent = json.loads(self.setting(key) or 'null')
        if intent and intent.get('continuous') and intent.pop('inspection', False):
            self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                            ('main_sync_inspection:' + task['id'], json.dumps(intent)))
            if (not intent.get('commit') and not self.active_check(task['id'])
                    and not self.refresh_merge_head(task['build_worktree'])):
                intent = None
            self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                            (key, json.dumps(intent) if intent else ''))
        self.db.execute('DELETE FROM settings WHERE key=?', ('main_sync_error:' + task['id'],))

    def count_main_sync_round(self, task, original, main):
        rounds = json.loads(self.setting('integration_rounds:' + task['id']) or '{}')
        if (self.lease_holder_live(task) and
                (original['state'] in ('approved', 'integrating') or rounds.get('count', 0))):
            count = self.count_integration_round(task, main)
            if count >= 2:
                self.grant_integration_lease(task, count)

    def main_sync_pending(self, task):
        try:
            intent = json.loads(self.setting('build_refresh:' + task['id']) or 'null')
            return bool(intent and intent.get('continuous'))
        except (ValueError, AttributeError):
            return True
