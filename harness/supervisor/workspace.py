class WorkspaceMixin:
    def private_bundle_export_pending(self, task):
        bundle = self.cfg.raw.get('bundle')
        if task['state'] != 'done' or not bundle or not task.get('build_worktree'):
            return False
        source = Path(task['build_worktree']) / bundle['source']
        try:
            eligible = stat.S_ISDIR(source.stat().st_mode) and stat.S_ISREG((source / 'index.html').stat().st_mode)
        except FileNotFoundError:
            return False
        if not eligible:
            return False
        sha = task.get('approved_sha')
        if not sha or not SHA_RE.fullmatch(sha):
            return True
        exported = read_json(self.state_dir / 'releases' / sha / 'build.json')
        return not isinstance(exported, dict) or exported.get('task') != task['id'] or exported.get('candidate_sha') != sha

    def clear_private_task(self, task_id):
        data = self.cfg.private_data
        if self._tx_depth or self.db.in_transaction or not data or not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            return
        task = self.task(task_id)
        if task and task['state'] not in ('done', 'superseded'):
            return
        if any(j['task_id'] == task_id for j in self.live_jobs()) or self.active_check(task_id):
            return
        if task and self.private_bundle_export_pending(task):
            return
        try:
            with private_tasks_root(data) as scratch:
                info = os.stat(task_id, dir_fd=scratch, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    raise SupervisorError('private task scratch is not a real directory: %s' % task_id)
                if not task and now() - info.st_mtime < 86400:
                    return
                if not shutil.rmtree.avoids_symlink_attacks:
                    raise SupervisorError('safe private task cleanup is unavailable')
                shutil.rmtree(task_id, dir_fd=scratch)
        except FileNotFoundError:
            return
        self.event(task_id if task else None, 'private task scratch removed: %s/.tasks/%s (%s)'
                   % (data['path'], task_id, task['state'] if task else 'abandoned for 24h'))

    def sweep_private_tasks(self):
        if self._tx_depth or self.db.in_transaction or not self.cfg.private_data:
            return
        try:
            with private_tasks_root(self.cfg.private_data) as scratch:
                names = os.listdir(scratch)
        except FileNotFoundError:
            return
        except (OSError, SupervisorError) as e:
            self.private_cleanup_failure('root', e)
            return
        for name in names:
            try:
                self.clear_private_task(name)
            except (OSError, SupervisorError) as e:
                self.private_cleanup_failure(name, e)

    def private_cleanup_failure(self, name, error):
        key = 'private_task_cleanup_error:' + name
        message = clip(str(error), 1000)
        if self.setting(key) != message:
            self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)', (key, message))
            self.event(None, 'private task scratch cleanup deferred for %s: %s' % (name, message))

    def git(self, cwd, *args, check=True, timeout=600):
        rc, out, err = run_cmd([self.cfg.git, '-c', 'core.hooksPath=/dev/null', *args], cwd=cwd,
                               env=tool_env(), timeout=timeout)
        if check and rc != 0:
            raise SupervisorError('git %s failed (%s): %s' % (' '.join(map(str, args[:3])), rc, clip(err or out, 2000)))
        return out if check else (rc, out, err)

    def gh(self, *args, timeout=300):
        return run_cmd([self.cfg.gh, *args], cwd=str(self.state_dir), env=tool_env(), timeout=timeout)

    def guard_call(self, *args):
        for i in range(max(1, self.cfg.guard_retries)):
            rc, out, err = run_cmd([self.cfg.guard, *args], cwd=str(self.state_dir), env=tool_env(), timeout=600)
            if rc != 0 and GUARD_BUSY_TEXT in (out + err).lower():
                time.sleep(min(self.cfg.guard_retry * (2 ** i), 60))
                continue
            return rc, out, err
        raise GuardBusy('worktree-guard lock busy after %d tries' % self.cfg.guard_retries)

    def guard_finish(self, task, path, reason):
        if not path or not Path(path).exists():
            return
        disposition = None
        try:
            self.unmount_private_data(task, path)
        except (SupervisorError, OSError) as e:
            disposition = 'finish deferred: %s' % e
        if disposition is None:
            self.clear_scratch(task['id'], path)
            try:
                cleared = self.clear_build_output(path)
            except (SupervisorError, OSError) as e:
                cleared = {'removed': [], 'kept': 'clean failed: %s' % clip(str(e), 300)}
            message = self.build_output_message(path, cleared)
            if message:
                with self.tx(immediate=True):
                    self.event(task['id'], message)
            try:
                if re.search(r'-[ri]\d+$', Path(path).name):
                    self.guard_call('register', '--path', path, '--disposable')
                rc, out, err = self.guard_call('finish', '--path', path, '--reason', reason)
                disposition = clip((out or err).strip().splitlines()[-1] if (out or err).strip() else 'rc=%s' % rc, 500)
            except GuardBusy as e:
                disposition = 'finish deferred: %s' % e
        with self.tx(immediate=True):
            retained = [r for r in (self.task(task['id']).get('retained') or []) if r.get('path') != path]
            if Path(path).exists():
                retained.append({'path': path, 'reason': reason, 'guard': disposition, 'at': iso(now())})
            task['retained'] = retained
            self.upd(task['id'], retained=retained)
            self.event(task['id'], 'guard finish %s: %s' % (path, disposition))

    def scratch_refusal(self, tree, rel):
        target = os.path.join(tree, rel)
        if os.path.islink(target):
            return 'symlink'
        if not os.path.isdir(target):
            return 'not a directory'
        if os.path.realpath(target) != os.path.join(tree, rel):
            return 'resolves outside the worktree'
        rc, _, err = self.git(tree, 'check-ignore', '-q', '--', rel, check=False)
        if rc != 0:
            return 'not gitignored' if rc == 1 else 'git check-ignore failed: %s' % clip(err, 200)
        rc, out, err = self.git(tree, 'ls-files', '-z', '--', rel, check=False)
        if rc != 0 or out.strip('\0'):
            return 'contains tracked files' if rc == 0 else 'git ls-files failed: %s' % clip(err, 200)
        return None

    def clear_scratch(self, task_id, path):
        if not self.cfg.scratch_dirs or not path:
            return
        task = self.task(task_id)
        owned_trees = {task['build_worktree']} | {r.get('path') for r in (task['retained'] or [])}
        if task['state'] != 'done' or task['integration_phase'] != 'merged' or path not in owned_trees:
            return
        if os.path.islink(path) or not os.path.isdir(path):
            return
        tree = os.path.realpath(path)
        if self.cfg.worktree_root not in Path(tree).parents:
            return
        messages = []
        for rel in self.cfg.scratch_dirs:
            if not os.path.lexists(os.path.join(tree, rel)):
                continue
            refusal = self.scratch_refusal(tree, rel)
            if refusal:
                messages.append('scratch %s kept in %s: %s' % (rel, path, refusal))
                continue
            try:
                shutil.rmtree(os.path.join(tree, rel))
                messages.append('scratch %s cleared from %s' % (rel, path))
            except OSError as e:
                messages.append('scratch %s clear failed in %s: %s' % (rel, path, clip(str(e), 300)))
        if messages:
            with self.tx(immediate=True):
                for message in messages:
                    self.event(task_id, message)

    def registry_owner(self, tree):
        registry = read_json(self.cfg.guard_registry)
        if not isinstance(registry, dict):
            return None
        for row in registry.values():
            if isinstance(row, dict) and isinstance(row.get('path'), str) and os.path.realpath(row['path']) == tree:
                return row.get('owner')
        return None

    def build_output_refusal(self, path, sweep=False):
        if os.path.islink(path) or not os.path.isdir(path):
            return 'not a directory'
        tree = os.path.realpath(path)
        if self.cfg.worktree_root not in Path(tree).parents:
            return 'outside worktree_root'
        if tree == os.path.realpath(self.cfg.repo):
            return 'primary checkout'
        rc, out, _ = self.git(str(self.cfg.repo), 'worktree', 'list', '--porcelain', check=False)
        if rc != 0:
            return 'git worktree list failed'
        entries = [block.splitlines() for block in out.strip().split('\n\n') if block.strip()]
        linked = {os.path.realpath(lines[0][len('worktree '):]): any(line.split(' ')[0] == 'locked' for line in lines)
                  for lines in entries[1:] if lines and lines[0].startswith('worktree ')}
        if tree not in linked:
            return 'not a linked worktree of the project repository'
        if linked[tree]:
            return 'worktree is locked'
        rc, top, _ = self.git(tree, 'rev-parse', '--show-toplevel', check=False)
        if rc != 0 or os.path.realpath(top.strip()) != tree or not os.path.isfile(os.path.join(tree, '.git')):
            return 'not a linked worktree of the project repository'
        owner = self.registry_owner(tree)
        if owner != self.cfg.owner:
            return 'registered to %s, not %s' % (owner or 'no owner', self.cfg.owner)
        paths = (path, tree)
        for row in self.db.execute('SELECT id, state FROM tasks WHERE build_worktree IN (?,?)', paths).fetchall():
            if row['state'] not in ('done', 'superseded'):
                return 'build tree of %s task %s' % (row['state'], row['id'])
        if sweep:
            live = self.db.execute('SELECT 1 FROM jobs WHERE worktree IN (?,?) AND state IN (%s)'
                                   % ','.join('?' * len(LIVE_JOB_STATES)), paths + LIVE_JOB_STATES).fetchone()
            running = self.db.execute("SELECT 1 FROM checks WHERE worktree IN (?,?) AND state='running'", paths).fetchone()
            if live or running:
                return 'in use by a live job or check'
            active = json.loads(self.setting('environment_preflight', 'null') or 'null')
            preflight = read_json(Path(active['check_dir']) / 'tree.json') if active else None
            if preflight and os.path.realpath(preflight.get('path') or '') == tree:
                return 'environment preflight in progress'
        rc, status, err = self.git(tree, 'status', '--porcelain', '-z', '--untracked-files=all', check=False)
        if rc != 0:
            return 'git status failed: %s' % clip(err, 200)
        if status.strip('\0'):
            return 'uncommitted work'
        return None

    def clear_build_output(self, path, apply=True, sweep=False):
        refusal = self.build_output_refusal(path, sweep=sweep)
        if refusal:
            return {'removed': [], 'kept': refusal}
        args = ['-c', 'core.quotePath=false', 'clean', '-fdX' if apply else '-ndX']
        if self.cfg.private_data:
            args += ['-e', '!/' + self.cfg.private_data['mount'].strip('/')]
        rc, out, err = self.git(os.path.realpath(path), *args, check=False)
        prefix = 'Removing ' if apply else 'Would remove '
        removed = [line[len(prefix):] for line in out.splitlines() if line.startswith(prefix)]
        return {'removed': removed, 'kept': None if rc == 0 else 'git clean failed: %s' % clip(err or out, 300)}

    @staticmethod
    def build_output_message(path, cleared, verb='cleared from'):
        removed = cleared['removed']
        listed = ', '.join(removed[:8]) + (' and %d more' % (len(removed) - 8) if len(removed) > 8 else '')
        if removed and cleared['kept']:
            return 'build output partly %s %s (%s): %s' % (verb, path, listed, cleared['kept'])
        if removed:
            return 'build output %s %s: %s' % (verb, path, listed)
        if cleared['kept'] and cleared['kept'].startswith(('git clean failed', 'clean failed')):
            return 'build output kept in %s: %s' % (path, cleared['kept'])
        return None

    def sweep_build_output(self, apply=True):
        registry = read_json(self.cfg.guard_registry)
        if not isinstance(registry, dict):
            raise SupervisorError('worktree-guard registry is missing or unreadable: %s' % self.cfg.guard_registry)
        rows = sorted((row for row in registry.values() if isinstance(row, dict) and isinstance(row.get('path'), str)
                       and row.get('owner') == self.cfg.owner and row.get('finished_at')
                       and row.get('disposition') not in (None, 'removed')
                       and os.path.isdir(row['path'])), key=lambda row: row['path'])
        lines, cleaned, considered = [], 0, 0
        for row in rows:
            path = row['path']
            if self.cfg.worktree_root not in Path(os.path.realpath(path)).parents:
                continue
            considered += 1
            task = self.task(row['task']) if isinstance(row.get('task'), str) else None
            try:
                cleared = self.clear_build_output(path, apply=apply, sweep=True)
            except (SupervisorError, OSError) as e:
                cleared = {'removed': [], 'kept': 'clean failed: %s' % clip(str(e), 300)}
            if cleared['removed']:
                cleaned += 1
            message = self.build_output_message(path, cleared, 'swept from' if apply else 'would be swept from')
            lines.append(message or '%s: %s' % (path, cleared['kept'] or 'no ignored output'))
            if not apply or not cleared['removed']:
                continue
            with self.tx(immediate=True):
                self.event(task['id'] if task else None, message)
            if task:
                reason = next((r.get('reason') for r in task['retained'] or [] if r.get('path') == path), None)
                self.guard_finish(task, path, reason or 'build output swept')
                lines.append('%s: guard %s' % (path, 'removed it' if not Path(path).exists() else
                             next((r.get('guard') for r in self.task(task['id'])['retained'] or []
                                   if r.get('path') == path), 'retained it')))
        lines.append('%s ignored build output in %d of %d supervisor-owned retained trees'
                     % ('removed' if apply else 'would remove', cleaned, considered))
        return lines

    def guard_retention_reasons(self, limit=3):
        registry = read_json(self.cfg.guard_registry)
        if not isinstance(registry, dict):
            return []
        counts = {}
        for row in registry.values():
            if not isinstance(row, dict) or row.get('disposition') == 'removed' or not isinstance(row.get('path'), str):
                continue
            p = Path(row['path'])
            if not p.is_dir() or self.cfg.worktree_root not in p.resolve().parents:
                continue
            reason = str(row.get('disposition') or 'unrecorded')
            counts[reason] = counts.get(reason, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]

    def fetch(self):
        self.git(self.cfg.repo, 'fetch', '--quiet', self.cfg.remote, self.cfg.base_branch)
        return self.git(self.cfg.repo, 'rev-parse', '%s/%s' % (self.cfg.remote, self.cfg.base_branch)).strip()
