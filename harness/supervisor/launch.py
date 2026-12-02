class LaunchMixin:
    def infra_failure(self, task, kind, detail):
        task = self.task(task['id'])
        n = (task['infra_failures'] or 0) + 1
        self.upd(task['id'], infra_failures=n, cooldown_until=now() + self.cfg.infra_cooldown)
        if self.add_failure(task, kind, detail, counted=False):
            return
        if n >= self.cfg.max_attempts * 2 and not NETWORK_RE.search(detail or ''):
            self.block(task, 'Repeated infrastructure failures (%s); see failures. Resolve then `resume --task %s`.' % (kind, task['id']))


    def new_tree(self, task, kind):
        seq = (task['tree_seq'] or 0)
        while True:
            seq += 1
            suffix = '%s-%s%d' % (task['id'].lower(), kind, seq)
            branch = 'autopilot/%s' % suffix
            path = self.cfg.worktree_root / ('%s-%s' % (self.cfg.project, suffix))
            rc, _, _ = self.git(self.cfg.repo, 'show-ref', '--verify', '--quiet', 'refs/heads/' + branch, check=False)
            if not path.exists() and rc != 0:
                break
        self.upd(task['id'], tree_seq=seq)
        task['tree_seq'] = seq
        rc, out, err = self.guard_call('create', '--repo', str(self.cfg.repo), '--path', str(path),
                                       '--branch', branch, '--base', '%s/%s' % (self.cfg.remote, self.cfg.base_branch),
                                       '--owner', self.cfg.owner, '--task', task['id'])
        if rc != 0 or not path.exists():
            raise SupervisorError('guard create failed (%s): %s' % (rc, clip(err or out, 1500)))
        self.event(task['id'], 'created %s worktree %s on %s' % (kind, path, branch))
        return str(path), branch


    def private_data_ignored(self, wt):
        mount = self.cfg.private_data['mount']
        if self.git(wt, 'ls-files', '--cached', '-z', '--', mount).strip('\0'):
            return False
        rc, _, _ = self.git(wt, 'check-ignore', '--quiet', '--no-index', '--', mount, check=False)
        if rc not in (0, 1):
            raise SupervisorError('could not check private_data mount ignore rule in %s' % wt)
        return rc == 0

    def private_data_for(self, task):
        data = self.cfg.private_data
        if not data or 'mount_for' not in data:
            return data
        return data if task and task_matches_prefixes(task, data['mount_for']) else None

    def unmount_private_data(self, task, wt):
        if self.private_data_for(task):
            remove_private_mount(wt, self.cfg.private_data)
        else:
            remove_stale_private_mount(wt, self.cfg.private_data)

    def prepare_private_data(self, wt, task=None, scoped=True):
        data = self.private_data_for(task) if scoped else self.cfg.private_data
        if not data:
            remove_stale_private_mount(wt, self.cfg.private_data)
            return
        target = Path(data['path'])
        if target.resolve() != target or not target.is_dir():
            raise SupervisorError('private_data.path is missing or changed: %s' % target)
        link = private_mount_path(wt, data['mount'])
        if not self.private_data_ignored(wt):
            raise SupervisorError('private_data mount must be gitignored and untracked: %s' % link)
        if os.path.lexists(link):
            if link.is_symlink() and os.readlink(link) == data['path']:
                return
            raise SupervisorError('private_data mount already occupied: %s' % link)
        link = private_mount_path(wt, data['mount'], create_parents=True)
        link.symlink_to(target, target_is_directory=True)
        if not self.private_data_ignored(wt):
            remove_private_mount(wt, data)
            raise SupervisorError('private_data symlink is not gitignored: %s' % link)

    def private_data_writable(self, task, kind):
        data = self.private_data_for(task)
        if not data or kind != 'build' or not task:
            return False
        return task_matches_prefixes(task, data['writable_for'])

    def private_data_context(self, task, kind):
        data = self.private_data_for(task)
        if not data:
            return ''
        access = 'writable' if self.private_data_writable(task, kind) else 'read-only; do not modify its contents'
        return ('Persistent private data: %s -> %s (%s). This supervisor-managed, gitignored symlink '
                'is outside source ownership. Do not replace, remove, stage or commit the mount or its contents. '
                'Persistent writes are shared immediately across tasks and are not rolled back with Git. '
                'PRIVATE_TASK_DIR=%s/.tasks/%s/ is this task\'s scratch directory with the same access. '
                'Put intermediate outputs in PRIVATE_TASK_DIR and only final outputs in the canonical area. '
                'Scratch is removed when the task is done or superseded, after any bundle export.'
                % (data['mount'], data['path'], access, data['path'], task['id']))

    def private_task_environment(self, task):
        data = self.private_data_for(task)
        return {'PRIVATE_TASK_DIR': private_task_dir(data, task['id'])} if data else {}

    def create_job(self, task, kind, provider, worktree, attempt, prompt, schema):
        admission = self.machine_admission(essential=kind == 'answer')
        if admission['deferred']:
            raise CapacityDeferred(admission['reason'])
        secrets = worker_secret_env(self.cfg.worker_secrets, self.cfg.secret_roots, task, kind)
        if secrets:
            prompt += '\nScoped credentials are available in these environment variables: %s. Do not print their values or write them to files.\n' % ', '.join(sorted(secrets))
        self.prepare_private_data(worktree, task)
        private_env = self.private_task_environment(task)
        cur = self.db.execute(
            'INSERT INTO jobs(task_id, kind, provider, attempt, state, worktree, base_sha, candidate_sha, created_at) '
            'VALUES (?,?,?,?,?,?,?,?,?)',
            (task['id'], kind, provider, attempt, 'launching', worktree, task['base_sha'], task['candidate_sha'], now()))
        jid = cur.lastrowid
        jd = self.state_dir / 'jobs' / ('%s-%s-%d' % (task['id'], kind, jid))
        if kind != 'answer' and not self.capacity.reserve(provider, jd, self.live_jobs()):
            shared = self.provider_capacity(provider, read_only=True)
            raise CapacityDeferred(shared.get('reservation_reason') or '%s is at its machine-wide limit' % provider)
        try:
            jd.mkdir(parents=True)
            environment = job_scratch_environment(worktree, 'model-%d' % jid)
            prompt += ('\nPut scratch clones, caches and copies under $TMPDIR (%s), never /tmp or /private/tmp directly. '
                       'The npm cache is $npm_config_cache (%s).\n' % (environment['TMPDIR'], environment['npm_config_cache']))
            (jd / 'prompt.txt').write_text(redact(prompt))
            write_json(jd / 'schema.json', schema)
            argv = self.provider_argv(provider, kind, worktree, jd, schema, task)
            host_guard = str(hostguard.install(self.state_dir / 'hostguard')) if self.cfg.host_guard else None
            write_json(jd / 'meta.json', {
                'job_id': jid, 'task': task['id'], 'kind': kind, 'provider': provider,
                'worktree': worktree, 'guard': self.cfg.guard, 'owner': self.cfg.owner, 'argv': argv,
                'host_guard': host_guard,
                'environment': environment,
                'private_data': self.private_data_for(task),
                'private_task_dir': private_env.get('PRIVATE_TASK_DIR'),
                'worker_secrets': self.cfg.worker_secrets, 'secret_roots': self.cfg.secret_roots,
                'owned_paths': task['owned_paths'],
                'result_from_stdout': bool(self.cfg.worker_secrets) and provider == 'codex',
            })
            self.db.execute('UPDATE jobs SET job_dir=? WHERE id=?', (str(jd), jid))
        except BaseException:
            self.capacity.release(jd)
            raise
        return jid, jd

    def review_needs_network(self, task):
        owned = (task or {}).get('owned_paths') or []
        return any(path_matches(o, pat) or path_matches(pat, o) for o in owned for pat in self.cfg.network_review_paths)

    def provider_argv(self, provider, kind, worktree, jd, schema, task=None):
        pcfg = self.cfg.providers[provider]
        exe = pcfg['executable']
        if provider == 'codex':
            argv = [exe, 'exec', '--json', '--output-schema', str(jd / 'schema.json'), '-C', worktree]
            if not self.cfg.worker_secrets:
                argv += ['-o', str(jd / 'result.json')]
            data = self.private_data_for(task)
            if data:
                writable = self.private_data_writable(task, kind)
                access = 'write' if writable else 'read'
                profile = self.private_profile(access, (kind == 'review' and self.review_needs_network(task))
                                               or self.private_build_needs_network(task, kind))
                argv += ['-c', 'permissions.autopilot_private=' + profile,
                         '-c', 'default_permissions="autopilot_private"',
                         '-c', 'approval_policy="never"']
                if writable:
                    argv += ['--add-dir', data['path']]
            elif kind == 'review':
                argv += ['--sandbox', 'workspace-write']
                if self.review_needs_network(task):
                    argv += ['-c', 'sandbox_workspace_write.network_access=true']
            else:
                argv += ['--approve-for-me']
            return argv + ['-']
        if provider == 'claude':
            argv = [exe, '-p', '--output-format', 'json', '--json-schema', json.dumps(schema),
                    '--permission-mode', 'auto', '--permission-prompts', 'none']
            if pcfg.get('allowed_tools'):
                argv += ['--allowedTools', ','.join(pcfg['allowed_tools'])]
            deny = ['Agent'] + (['Edit', 'Write', 'NotebookEdit'] if kind == 'review' else [])
            data = self.private_data_for(task)
            if data:
                writable = self.private_data_writable(task, kind)
                sandbox = {'enabled': True, 'failIfUnavailable': True, 'allowUnsandboxedCommands': False,
                           'filesystem': {'disabled': False, 'allowWrite' if writable else 'denyWrite': [data['path']]}}
                settings = {'sandbox': sandbox}
                if writable:
                    argv += ['--add-dir', data['path']]
                else:
                    paths = [data['path'], str(Path(worktree) / data['mount'])]
                    settings['permissions'] = {'deny': ['%s(/%s/**)' % (tool, path)
                                                       for tool in ('Edit', 'Write', 'NotebookEdit') for path in paths]}
                argv += ['--settings', json.dumps(settings)]
            return argv + ['--disallowedTools', ','.join(deny)]
        raise SupervisorError('no job recipe for provider %s' % provider)

    def spawn(self, jid, jd):

        self.db.commit()
        log = open(jd / 'wrapper.log', 'ab')
        try:
            meta = read_json(jd / 'meta.json')
            environment = dict(child_env(), **job_scratch_environment(meta['worktree'], 'model-%d' % jid))
            p = subprocess.Popen([sys.executable, str(SCRIPT), '_job', '--job-dir', str(jd)],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 cwd=str(self.state_dir), env=environment, start_new_session=True, close_fds=True)
        except OSError:
            self.capacity.release(jd)
            raise
        finally:
            log.close()
        self.children[p.pid] = p
        self.job_upd(jid, pid=p.pid, proc_start=proc_start(p.pid), state='running', started_at=now())
        return p.pid

    def launch_build(self, task):
        if (self.active_check(task['id']) or self.main_sync_pending(task) or self.check_dispatch_paused(task)
                or any(j['task_id'] == task['id'] for j in self.live_jobs())):
            return
        claim = task
        attempt = (task['attempt'] or 0)
        resolving = (task.get('conflict') or {}).get('state') in ('pending', 'merging')
        if attempt >= self.cfg.max_attempts and not resolving:
            self.block(task, 'Reached max_attempts (%d); see failures/findings. A materially different approach is needed.' % attempt)
            return
        main = self.fetch()
        wt = task['build_worktree']
        created = False
        if resolving:
            task = self.prepare_conflict_merge(task, claim)
            if task is None:
                return
        elif not (wt and Path(wt).exists() and task['base_sha']):
            base = self.git(self.cfg.repo, 'rev-parse', '%s/%s' % (self.cfg.remote, self.cfg.base_branch)).strip()
            wt, branch = self.new_tree(task, 'b')
            created = True
            head = self.git(wt, 'rev-parse', 'HEAD').strip()
            if head != base:
                raise SupervisorError('new worktree HEAD %s != base %s' % (head, base))
            if task.get('candidate_dependency'):
                dependency = task['candidate_dependency']
                patch = self.git(self.cfg.repo, 'diff', '--binary', '--no-ext-diff', '--no-renames',
                                 dependency['base'], dependency['sha'], '--', *task['owned_paths'])
                if patch:
                    argv = [self.cfg.git, '-c', 'core.hooksPath=/dev/null', 'apply']
                    rc, out, err = run_cmd(argv + ['--check'], cwd=wt, env=tool_env(), stdin_text=patch)
                    if rc == 0:
                        rc, out, err = run_cmd(argv, cwd=wt, env=tool_env(), stdin_text=patch)
                        if rc:
                            raise SupervisorError('could not apply pinned candidate changes: %s' % clip(err or out, 2000))
                    else:
                        rc3, out3, err3 = run_cmd(argv + ['--3way'], cwd=wt, env=tool_env(), stdin_text=patch)
                        unmerged = self.git(wt, 'diff', '--name-only', '--diff-filter=U').split() if rc3 else []
                        if rc3:
                            self.git(wt, 'reset', '--hard', '--quiet', 'HEAD', check=False)
                            self.git(wt, 'clean', '-fdq', check=False)
                            ports = self.state_dir / 'split-ports'
                            ports.mkdir(exist_ok=True)
                            port = ports / ('%s-%s.patch' % (task['id'], dependency['sha'][:12]))
                            port.write_text(patch)
                            self.add_failure(task, 'pinned_port', 'The pinned candidate %s changes do not apply to current main '
                                             '(%s). Port them by hand from %s, keeping their intent, then complete the task.'
                                             % (dependency['sha'], clip(err3 or err, 800), port), counted=False, repeat_check=False)
                            self.event(task['id'], 'pinned candidate %s did not apply to main; builder will port from %s%s'
                                       % (dependency['sha'][:12], port, (' (conflicts: %s)' % ', '.join(unmerged[:10])) if unmerged else ''))
                        else:
                            self.git(wt, 'reset', '--quiet', check=False)
                            self.event(task['id'], 'pinned candidate %s applied with a 3-way merge' % dependency['sha'][:12])
                        task = self.task(task['id'])
            if not self.upd(task['id'], expected_state=claim['state'], require_unheld=True,
                            build_worktree=wt, branch=branch, base_sha=base, candidate_sha=None,
                            reviewed_sha=None, approved_sha=None, pr_number=None, pr_url=None, integration_phase=None):
                self.guard_finish(task, wt, 'build setup claim lost; work preserved')
                return
            task = self.task(task['id'])
        elif task['base_sha'] != main or self.setting('build_refresh:' + task['id']):
            if not self.refresh_build_base(task, main, background=True):
                return
            task = self.task(task['id'])
            if task['base_sha'] != main:
                conflicts = json.loads(self.setting('refresh_conflicts:' + task['id']) or 'null')
                if conflicts:
                    head = self.git(wt, 'rev-parse', 'HEAD').strip()
                    n = (task['integration_attempt'] or 0) + 1
                    conflict = dict(conflicts, state='pending', detected_main=main, candidate=head,
                                    base=task['base_sha'], round=n, at=now(), failed=0)
                    self.upd(task['id'], candidate_sha=head, reviewed_sha=None, approved_sha=None,
                             conflict=conflict, integration_phase=None, integration_attempt=n)
                    if n > self.cfg.max_attempts:
                        self.block(self.task(task['id']), 'Main sync hit %d conflict rounds; candidate %s preserved.' % (n, head))
                        return
                    task = self.prepare_conflict_merge(self.task(task['id']), claim)
                    if task is None:
                        return
                    resolving = True
                else:
                    self.block(task, 'Build must start on current main %s; refresh deferred with worker edits preserved. '
                               'Resolve the retained index or working changes, then resume.' % main)
                    return
        self.prepare_private_data(wt, task)
        prompt = self.build_prompt(task)
        repairs = self.repair_findings(task)
        with self.tx():
            claimed = self.claim_task(claim, 'building')
            if claimed:
                jid, jd = self.create_job(task, 'build', task['provider'], wt, attempt if resolving else attempt + 1,
                                          prompt, DECLARED_BUILD_SCHEMA if self.declared_ownership(task) else BUILD_SCHEMA)
                if resolving:
                    self.upd(task['id'], conflict=dict(task['conflict'], job=jid))
                if repairs:
                    write_json(jd / 'repair_context.json', {'ids': [f['id'] for f in repairs],
                                                            'previous': task['candidate_sha']})
                self.db.execute('DELETE FROM settings WHERE key IN (?,?)',
                                ('refresh_conflicts:' + task['id'], 'refresh_deferred:' + task['id']))
        if not claimed:
            if created:
                self.guard_finish(task, wt, 'build dispatch claim lost; work preserved')
            return
        pid = self.spawn(jid, jd)
        if resolving:
            self.event(task['id'], 'conflict-resolution build job %d launched (%s merging main %s; attempt count stays %d, pid %d)'
                       % (jid, task['provider'], task['conflict']['main'][:12], attempt, pid))
        else:
            self.event(task['id'], 'build job %d launched (%s attempt %d, pid %d)' % (jid, task['provider'], attempt + 1, pid))

    def prepare_conflict_merge(self, task, claim):
        wt, cand = task['build_worktree'], task['candidate_sha']
        if not (wt and Path(wt).is_dir() and cand and SHA_RE.match(cand)):
            self.block(task, 'Conflict-resolution build needs the retained tree and candidate (tree %s, candidate %s); '
                       'evidence preserved.' % (wt, cand))
            return None
        conflict = task['conflict']
        if conflict['state'] == 'pending':
            main = self.git(self.cfg.repo, 'rev-parse', '%s/%s' % (self.cfg.remote, self.cfg.base_branch)).strip()
            if not self.upd(task['id'], expected_state=claim['state'], require_unheld=True, base_sha=main,
                            conflict=dict(conflict, state='merging', main=main)):
                return None
            task = self.task(task['id'])
            conflict = task['conflict']
        main = conflict['main']
        head = self.git(wt, 'rev-parse', 'HEAD').strip()
        if head != cand or task['base_sha'] != main:
            self.block(task, 'Conflict-resolution tree HEAD %s is not candidate %s (base %s, merging %s); tree preserved.'
                       % (head, cand, task['base_sha'], main))
            return None
        if self.merge_head(wt) == main:
            return task
        left = self.unfinished_git_state(wt)
        if left:
            self.block(task, 'Cannot start the conflict-resolution merge of main %s in %s: %s; tree preserved.'
                       % (main, wt, ', '.join(left)))
            return None
        rc, out, err = self.git(wt, 'merge', '--no-ff', '--no-commit', main, check=False)
        if self.merge_head(wt) != main:
            if self.merge_head(wt):
                self.git(wt, 'merge', '--abort', check=False)
            raise SupervisorError('could not start the conflict-resolution merge of main %s: %s' % (main, clip(err or out, 1500)))
        files = self.unmerged_paths(wt)
        self.upd(task['id'], conflict=dict(conflict, files=files or conflict.get('files') or [], setup_at=now()))
        self.event(task['id'], 'conflict-resolution merge of main %s started in %s; %d conflicted files: %s'
                   % (main[:12], wt, len(files), file_list_json(files)))
        return self.task(task['id'])

    def build_git_operation(self, wt):
        for name in ('rebase-merge', 'rebase-apply', 'sequencer', 'REBASE_HEAD', 'CHERRY_PICK_HEAD',
                     'REVERT_HEAD', 'MERGE_AUTOSTASH'):
            path = self.git(wt, 'rev-parse', '--git-path', name).strip()
            if (Path(wt) / path).exists():
                return name
        return None

    def refresh_hidden_index(self, wt):
        flags = self.git(wt, 'ls-files', '-v', '-z').split('\0')
        return any(p and (p[0].islower() or p[0] == 'S') for p in flags)

    def refresh_working_state(self, wt):
        diff = self.git(wt, 'diff', '--binary', '--no-ext-diff', '--no-textconv', '--no-renames')
        paths = [p for p in self.git(wt, 'ls-files', '--others', '--exclude-standard', '-z').split('\0') if p]
        files = self.fingerprint(wt, paths)
        for p in paths:
            if (Path(wt) / p).is_symlink():
                files[p] = 'symlink:' + os.readlink(Path(wt) / p)
        return {'diff': hashlib.sha256(diff.encode()).hexdigest() if diff else '', 'untracked': files}

    def refresh_working_matches(self, wt, intent):
        expected = intent.get('working', {'diff': '', 'untracked': {}})
        return not self.refresh_hidden_index(wt) and self.refresh_working_state(wt) == expected

    def defer_build_refresh(self, task, main, detail):
        deferred = json.dumps({'main': main, 'reason': detail})
        with self.tx(immediate=True):
            unchanged = self.setting('refresh_deferred:' + task['id']) == deferred
            self.db.execute('DELETE FROM settings WHERE key IN (?,?)',
                            ('build_refresh:' + task['id'], 'refresh_conflicts:' + task['id']))
            self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                            ('refresh_deferred:' + task['id'], deferred))
            if not unchanged:
                self.event(task['id'], 'repair base refresh deferred; worker edits preserved: ' + detail)
        return True

    def refresh_merge_head(self, wt):
        rc, out, _ = self.git(wt, 'rev-parse', '--verify', '--quiet', 'MERGE_HEAD', check=False)
        return out.strip() if rc == 0 else None

    def abort_build_refresh(self, task, intent):
        wt = task['build_worktree']
        conflicts = [p for p in self.git(wt, 'diff', '--name-only', '--diff-filter=U', '-z').split('\0') if p]
        if conflicts:
            self.set_setting('refresh_conflicts:' + task['id'], json.dumps({'main': intent['main'], 'files': conflicts}))
        self.git(wt, 'merge', '--abort')
        if (self.git(wt, 'rev-parse', 'HEAD').strip() != intent['head']
                or self.refresh_merge_head(wt) or self.git(wt, 'ls-files', '-u').strip()
                or self.git(wt, 'write-tree').strip() != self.git(wt, 'rev-parse', intent['head'] + '^{tree}').strip()
                or not self.refresh_working_matches(wt, intent)):
            raise SupervisorError('repair refresh abort did not restore the original index and working files; evidence retained')
        self.set_setting('build_refresh:' + task['id'], '')
        return bool(conflicts)

    def record_build_refresh(self, task, intent, main, result=None):
        wt = task['build_worktree']
        commit = intent['commit']
        parents = self.git(wt, 'show', '-s', '--format=%P', commit).strip().split()
        tree = self.git(wt, 'rev-parse', commit + '^{tree}').strip()
        if (parents != [intent['head'], intent['main']] or tree != intent['tree']
                or not self.is_ancestor(wt, intent['base'], intent['main'])
                or not self.is_ancestor(wt, intent['main'], main)):
            raise SupervisorError('repair refresh commit does not match durable supervisor intent')
        paths = [p for p in self.git(wt, 'diff', '--name-only', '--no-renames', '-z', intent['main'], commit).split('\0') if p]
        bad, pending = self.refresh_ownership_check(task, paths, wt)
        if intent.get('continuous') and not paths and intent['task']['state'] in ('approved', 'integrating', 'review_pending'):
            bad.append('empty after merging main')
        if bad:
            raise SupervisorError('repair merge violates ownership against fetched main: ' + ', '.join(bad))
        if (self.git(wt, 'ls-files', '-u').strip() or self.git(wt, 'write-tree').strip() != tree
                or not self.refresh_working_matches(wt, intent)):
            raise SupervisorError('repair refresh commit has unexpected index or working changes')
        merge_head = self.refresh_merge_head(wt)
        if merge_head:
            if merge_head != intent['main']:
                raise SupervisorError('repair refresh has an unexpected merge parent')
            self.git(wt, 'merge', '--quit')
        survives = bool(not pending and intent.get('continuous') and intent['task']['state'] in ('approved', 'integrating') and result and result[0]
                        and self.approval_survives(intent['task'], wt, intent['main'], commit))
        with self.tx(immediate=True):
            current = self.task(task['id'])
            if (current['base_sha'], current['candidate_sha'], current['build_worktree']) != (
                    intent['base'], intent['candidate'], wt):
                raise SupervisorError('repair refresh task context changed; evidence retained')
            bad, pending = self.refresh_ownership_check(current, paths, wt)
            if bad:
                raise SupervisorError('repair merge violates ownership against fetched main: ' + ', '.join(bad))
            fields = dict(base_sha=intent['main'], candidate_sha=commit,
                          reviewed_sha=None, approved_sha=None, approved_at=None,
                          review_attempt=current['review_attempt'] if intent.get('continuous') else 0,
                          check_evidence=None, integration_phase=None)
            if intent.get('continuous'):
                original = intent['task']
                ok, evidence = result or (True, [])
                fields['check_evidence'] = evidence
                if current['state'] == original['state'] and original['state'] in ('approved', 'integrating', 'review_pending'):
                    fields['state'] = 'review_pending' if ok else 'queued'
                    if survives and not pending:
                        rev = dict(original['last_review_result'] or {})
                        rev['carried_to'] = list(rev.get('carried_to') or []) + [
                            {'sha': commit, 'base': intent['main'], 'from': original['approved_sha'], 'at': iso(now())}]
                        fields.update(state='approved', approved_sha=commit, reviewed_sha=commit,
                                      approved_at=now(), last_review_result=rev,
                                      merge_order_at=self.approval_order_at(current))
                    elif not ok:
                        fields['integration_attempt'] = (current['integration_attempt'] or 0) + 1
                        fields['findings'] = [{'severity': 'blocking', 'file': '', 'detail':
                            'Checks after continuous main sync failed: ' + json.dumps(evidence[-1:])}]
                self.event(task['id'], 'continuous main sync %s -> %s; %s' % (
                    intent['head'][:12], commit[:12], 'approval carried after checks' if fields.get('approved_sha')
                    else 'candidate updated; exact-SHA review required before approval'))
            pending_key = 'pending_scope_extensions:' + task['id']
            if pending:
                if current['state'] in ('review_pending', 'approved', 'integrating'):
                    fields['state'] = 'queued'
                if self.pending_scope_extensions(current) != pending:
                    self.event(task['id'], 'SCOPE EXTENSIONS PENDING; next build must declare: ' + file_list_json(pending))
                self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)', (pending_key, json.dumps(pending)))
            else:
                self.db.execute('DELETE FROM settings WHERE key=?', (pending_key,))
            self.upd(task['id'], **fields)
            if intent.get('continuous') and current['state'] == intent['task']['state']:
                if result and not result[0]:
                    self.reset_integration_rounds(task['id'])
                    self.add_failure(self.task(task['id']), 'stale_merge_checks', json.dumps(result[1][-1:]), counted=False)
                    if fields.get('integration_attempt', 0) > self.cfg.max_attempts:
                        self.block(self.task(task['id']), 'Main sync hit %d failed carry rounds; candidate %s preserved.'
                                   % (fields['integration_attempt'], commit))
                else:
                    self.count_main_sync_round(self.task(task['id']), intent['task'], intent['main'])
            self.db.execute('DELETE FROM settings WHERE key IN (?,?,?,?)',
                            ('build_refresh:' + task['id'], 'refresh_conflicts:' + task['id'],
                             'refresh_deferred:' + task['id'], 'main_sync_error:' + task['id']))
            self.event(task['id'], 'supervisor refreshed repair base to %s in merge %s' % (intent['main'], commit))
