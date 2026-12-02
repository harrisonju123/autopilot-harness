class SetupMixin:
    def sync_tick(self):
        if not self.cfg.fetch_interval or now() < self._sync_next:
            return
        self._sync_next = now() + self.cfg.fetch_interval
        self.sync_primary()
        self.check_config()

    def primary_incident(self, kind, message):
        if self.setting('primary_sync_incident') != kind:
            self.set_setting('primary_sync_incident', kind)
            self.event(None, message)

    def clear_primary_incident(self):
        if self.setting('primary_sync_incident') is not None:
            self.db.execute('DELETE FROM settings WHERE key=?', ('primary_sync_incident',))
            self.db.commit()
            self.event(None, 'primary checkout sync resumed')

    def sync_primary(self):
        repo, base = self.cfg.repo, self.cfg.base_branch
        try:
            remote = self.fetch()
            local = self.git(repo, 'rev-parse', '--verify', 'refs/heads/' + base).strip()
            target = '%s/%s %s' % (self.cfg.remote, base, remote[:12])
            branch = self.git(repo, 'branch', '--show-current').strip()
            if branch != base:
                return self.primary_incident('branch:' + (branch or 'detached'),
                                             'primary checkout is on %s, not %s; %s not fast-forwarded, checkout left untouched'
                                             % (branch or 'a detached HEAD', base, target))
            if self.tree_status(repo).strip():
                return self.primary_incident('dirty', 'primary checkout has operator changes; %s not fast-forwarded, '
                                             'checkout left untouched' % target)
            if self.is_ancestor(repo, remote, local):
                return self.clear_primary_incident()
            if not self.is_ancestor(repo, local, remote):
                return self.primary_incident('diverged', 'primary checkout %s has commits not on %s; not fast-forwarded, '
                                             'checkout left untouched' % (base, target))
            self.git(repo, 'merge', '--ff-only', '--quiet', remote)
        except SupervisorError as e:
            return self.primary_incident('error', 'primary checkout sync deferred: %s' % clip(str(e), 1000))
        self.clear_primary_incident()
        self.event(None, 'primary checkout fast-forwarded %s..%s' % (local[:12], remote[:12]))
        self.reload_tasks()

    def check_config(self):
        try:
            data = self.cfg.path.read_bytes()
        except OSError as e:
            data, digest = None, 'unreadable:%s' % e
        else:
            digest = hashlib.sha256(data).hexdigest()
        if digest == self.cfg.digest:
            if self.restart_keys:
                self.event(None, 'config change reverted; restart cancelled')
            self._config_seen, self.restart_keys = None, None
            return
        if digest == self._config_seen:
            return
        self._config_seen, self.restart_keys = digest, None
        try:
            if data is None:
                raise SupervisorError(digest)
            fresh = Config(self.cfg.path, data)
        except Exception as e:
            self.event(None, 'CONFIG: change rejected; the running config stays in effect: %s' % clip(str(e), 1000))
            return
        missing = object()
        environment_keys = set(self.cfg.environment())
        if set(fresh.providers) != set(self.cfg.providers):
            environment_keys.discard('providers')
        changed = sorted(k for k in (set(fresh.raw) | set(self.cfg.raw)) - environment_keys
                         if fresh.raw.get(k, missing) != self.cfg.raw.get(k, missing))
        if not changed:
            self.cfg.digest, self._config_seen = digest, None
            return
        self.restart_keys = changed
        self.event(None, 'CONFIG: changed keys %s; supervisor restarts at the next safe point' % ', '.join(changed))

    def mid_merge(self):
        return [t['id'] for t in self.tasks("state='integrating' AND integration_phase='merge_requested'")]

    def restart_due(self):
        if not self.restart_keys:
            return False
        self.reload_environment()
        return not self._environment_waiting and not self.mid_merge()

    def is_ancestor(self, cwd, a, b):
        rc, _, _ = self.git(cwd, 'merge-base', '--is-ancestor', a, b, check=False)
        return rc == 0

    def verify_login(self, provider):
        exe = self.cfg.providers[provider]['executable']
        env = child_env()
        if provider == 'codex':
            rc, out, err = run_cmd([exe, 'login', 'status'], env=env, timeout=60)
            text = (out + err).lower()
            if rc == 0 and 'chatgpt' in text and 'api key' not in text:
                return True, 'codex: ChatGPT login'
            return False, 'codex is not logged in with ChatGPT (run `codex login` interactively)'
        if provider == 'claude':
            rc, out, err = run_cmd([exe, 'auth', 'status', '--json'], env=env, timeout=60)
            try:
                d = json.loads(out)
            except ValueError:
                d = {}
            if rc == 0 and d.get('loggedIn') is True and d.get('authMethod') == 'claude.ai'\
                    and d.get('apiProvider', 'firstParty') == 'firstParty':
                return True, 'claude: claude.ai login (%s)' % d.get('subscriptionType', 'subscription')
            return False, 'claude is not logged in with a claude.ai subscription (run `claude auth login`)'
        return False, 'unknown provider %s' % provider

    def reviewer_for(self, task):
        origin = (task.get('escalation') or {}).get('from')
        if origin and origin != task['provider'] and origin in self.cfg.providers:
            return origin
        others = [p for p in self.cfg.providers if p != task['provider']]
        return others[0] if others else None

    def rejected_findings(self, task):
        found, seen = [], set()
        rows = self.db.execute("SELECT candidate_sha, outcome, decision FROM jobs WHERE task_id=? AND kind='review' "
                               "ORDER BY id", (task['id'],)).fetchall()
        batches = []
        for r in rows:
            try:
                decision = json.loads(r['decision']) if r['decision'] else None
            except ValueError:
                decision = None
            try:
                res = json.loads(r['outcome'] or '{}')
            except ValueError:
                res = None
            res = res.get('result') if isinstance(res, dict) else None
            if not isinstance(res, dict) or \
                    str(res.get('reviewed_sha') or '').strip().lower() != r['candidate_sha']:
                res = None
            if decision is None and res is not None:
                verdict, findings = effective_review(res)
                decision = {'verdict': verdict, 'findings': findings}
            if isinstance(decision, dict) and decision.get('verdict') == 'revise':
                raw = [f for f in (res or {}).get('findings') or [] if isinstance(f, dict)]
                batches.append((r['candidate_sha'], raw + list(decision.get('findings') or [])))
        batches.append((task.get('candidate_sha'), task.get('findings') or []))
        for sha, findings in batches:
            for f in findings:
                if not isinstance(f, dict):
                    continue
                key = (f.get('severity'), f.get('file'), f.get('detail'))
                if key in seen:
                    continue
                seen.add(key)
                found.append({'severity': f.get('severity'), 'file': f.get('file') or '',
                              'detail': redact(f.get('detail')), 'candidate': sha})
        return found

    def escalate(self, task):
        target = self.reviewer_for(task)
        if task.get('escalation') or not target or target == task['provider']:
            return False
        rejected = task['attempt'] or 0
        escalation = {'from': task['provider'], 'to': target, 'after': rejected, 'at': now(),
                      'candidate': task['candidate_sha'], 'findings': self.rejected_findings(task),
                      'last_findings': list(task['findings'] or []), 'failures': list(task['failures'] or []),
                      'outcome': 'pending', 'outcome_at': None}
        self.upd(task['id'], state='queued', provider=target, escalation=escalation, attempt=0, review_attempt=0,
                 integration_attempt=0, infra_failures=0, findings=[], cooldown_until=0, question=None)
        self.event(task['id'], 'escalated to %s after %d rejected builds' % (target, rejected))
        return True

    def escalated_question(self, task, escalation, question):
        unresolved, seen = [], set()
        for f in list(task.get('findings') or []) + list(escalation.get('last_findings') or []):
            if not isinstance(f, dict):
                continue
            key = (f.get('severity'), f.get('file'), f.get('detail'))
            if key not in seen:
                seen.add(key)
                unresolved.append(f)
        context = ('Blocked again after escalation from %s to %s (after %s rejected builds); no further automatic '
                   'escalation.' % (escalation.get('from'), escalation.get('to'), escalation.get('after')))
        if parse_supervisor_message(question)['kind'] == 'harness_bug':
            lines = [question, context]
        else:
            lines = ['%s %s' % (context, question)]
        lines.append('Unresolved findings:')
        lines += ['- [%s] %s: %s' % (f.get('severity'), f.get('file') or '-',
                                     redact(f.get('detail')).strip().replace('\n', '\n  '))
                  for f in unresolved] or ['- none recorded; see the task failures']
        lines.append('Recommendation: answer these findings with direction or split the task, then run '
                     '`resume --task %s`.' % task['id'])
        return '\n'.join(lines)

    def escalation_records(self):
        records = []
        for t in self.tasks():
            e = t.get('escalation')
            if isinstance(e, dict):
                records.append({'task': t['id'], 'from': e.get('from'), 'to': e.get('to'), 'after': e.get('after'),
                                'at': e.get('at'), 'outcome': e.get('outcome'), 'outcome_at': e.get('outcome_at')})
        return records


    def init(self):
        data = self.cfg.tasks_file.read_bytes()
        tasks = parse_tasks_file(data)
        self.open_db(create=True)
        return len(self.apply_tasks_file(tasks, hashlib.sha256(data).hexdigest())['valid'])

    def tasks_file_digest(self):
        try:
            return hashlib.sha256(self.cfg.tasks_file.read_bytes()).hexdigest()
        except OSError:
            return None

    def reload_tasks(self):
        try:
            data = self.cfg.tasks_file.read_bytes()
        except OSError:
            return
        digest = hashlib.sha256(data).hexdigest()
        if digest == self.setting('tasks_file_sha'):
            return
        try:
            tasks = parse_tasks_file(data)
        except (SupervisorError, ValueError) as e:
            if self.setting('tasks_file_rejected') != digest:
                self.set_setting('tasks_file_rejected', digest)
                self.event(None, supervisor_event('blocked', 'tasks file change rejected; the previous queue stays in effect: %s' % e))
            return
        review = self.apply_tasks_file(tasks, digest)
        self.event(None, 'tasks file reloaded (%d definitions%s)' % (
            len(review['valid']), ', %d rejected' % len(review['rejected']) if review['rejected'] else ''))

    def tasks_rejected(self):
        try:
            record = json.loads(self.setting(TASKS_REJECTED_KEY) or '{}')
        except ValueError:
            record = {}
        return record if isinstance(record, dict) else {}

    def apply_tasks_file(self, tasks, digest):
        with self.tx(immediate=True):
            preferences = {r[0].split(':', 1)[1]: r[1] for r in self.db.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'provider_preference:%'")}
            existing = {t['id']: t for t in self.tasks()}
            review = review_tasks_file(tasks, self.cfg.providers, self.cfg.protected, existing, preferences)
            previous = self.tasks_rejected()
            self.sync_tasks([t for _, t in review['valid']], [i for i, _ in review['valid']], previous)
            self.record_rejections(tasks, review, previous, digest)
            self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)', ('tasks_file_sha', digest))
            self.db.execute('DELETE FROM settings WHERE key=?', ('tasks_file_rejected',))
        return review

    def record_rejections(self, tasks, review, previous, digest):
        record = {}
        for i, t in enumerate(tasks):
            label = review['labels'][i]
            if label not in review['rejected'] or label in record:
                continue
            reason = clip(review['rejected'][label], 1000)
            entry = {'reason': reason, 'digest': digest, 'at': now()}
            hold = clip(REJECTED_HOLD_PREFIX + reason + '. Fix the tasks file and check it with validate-tasks; '
                        'tasks depending on it wait.', 4000)
            row = self.task(label) if isinstance(t, dict) and t.get('id') == label else None
            if isinstance(t, dict) and t.get('id') == label and row is None:
                title = t.get('title') if isinstance(t.get('title'), str) and t['title'].strip() else label
                provider = t.get('provider') if isinstance(t.get('provider'), str) else ''
                self.db.execute('INSERT INTO tasks(id, ord, title, provider, depends_on, owned_paths, acceptance, state, '
                                'hold_reason, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                                (label, i, clip(title, 300), clip(provider, 100), '[]', '[]', '[]', 'blocked', hold, now()))
                entry['placeholder'] = True
            elif row is not None and rejection_held(row):
                before = previous.get(label) or {}
                entry.update(placeholder=bool(before.get('placeholder')), hold=before.get('hold'))
                self.upd(label, hold_reason=hold)
            elif row is not None and task_unstarted(row, self.setting('provider_preference:' + label)):
                entry['hold'] = row['hold_reason']
                self.upd(label, state='blocked', hold_reason=hold)
            elif row is not None:
                entry['started'] = True
            record[label] = entry
            self.event(label if isinstance(t, dict) and t.get('id') == label else None,
                       'BLOCKED: task %s rejected: %s' % (label, reason))
        present = {label for label, t in zip(review['labels'], tasks) if isinstance(t, dict) and t.get('id') == label}
        for label, entry in previous.items():
            row = self.task(label) if label not in record else None
            if row is None or not rejection_held(row) or label in present:
                continue
            if entry.get('placeholder') and not self.db.execute('SELECT 1 FROM jobs WHERE task_id=? LIMIT 1', (label,)).fetchone():
                self.db.execute('DELETE FROM tasks WHERE id=?', (label,))
                self.event(label, 'rejected task %s left the tasks file; its placeholder was removed' % label)
            else:
                self.upd(label, state='queued', hold_reason=entry.get('hold'), question=None)
                self.event(label, 'rejected task %s left the tasks file -> queued with its previous definition' % label)
        self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)', (TASKS_REJECTED_KEY, json.dumps(record)))

    def apply_environment(self, environment):
        for name, value in environment.items():
            setattr(self.cfg, name, copy.deepcopy(value))
            self.cfg.raw[name] = copy.deepcopy(value)
        os.environ['PATH'] = self._service_path
        prepend_path(self.cfg.tool_paths)
        self._toolchain = None

    def reload_environment(self):
        if not self._environment_started:
            saved = self.setting('environment_accepted')
            baseline = json.loads(saved) if saved else dict(self.cfg.environment(), private_data=None,
                                                           host_guard=True, network_review_paths=[])
            self.apply_environment(baseline)
            if not saved:
                self.set_setting('environment_accepted', json.dumps(baseline))
            self._environment_started = True
        try:
            data = self.cfg.path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if digest != self._environment_config_seen or self._requested_config is None:
                candidate = Config(self.cfg.path, data)
                if any(getattr(candidate, name) != getattr(self.cfg, name) for name in
                       ('repo', 'state_dir', 'worktree_root', 'project', 'guard', 'remote', 'base_branch')):
                    raise SupervisorError('project identity and lifecycle paths require a supervisor restart')
                if not candidate.billing_ok:
                    raise SupervisorError('subscription-login-only billing and api_fallback false are required')
                if set(candidate.providers) != set(self.cfg.providers):
                    raise SupervisorError('provider membership changes require a supervisor restart')
                self._requested_config = candidate
                self._environment_config_seen = digest
        except Exception as e:
            message = supervisor_event('health', 'config reload rejected; previous settings remain: %s' % e)
            if self.setting('environment_config_error') != message:
                self.set_setting('environment_config_error', message)
                self.event(None, message)
            self._requested_config = None
        else:
            self.db.execute('DELETE FROM settings WHERE key=?', ('environment_config_error',))
            self._commit()
        self._environment_waiting = bool(self.setting('environment_preflight')) or bool(
            self._requested_config and self._requested_config.environment() != self.cfg.environment()
            and self.setting('environment_rejected') != self._requested_config.digest)

    def environment_ready(self):
        active = json.loads(self.setting('environment_preflight', 'null'))
        if active:
            cd = Path(active['check_dir'])
            if not active['pid'] and now() - active['created_at'] < LAUNCH_GRACE_SECONDS:
                return False
            if self.check_alive(active, cd):
                return False
            report = read_json(cd / 'report.json')
            if not report:
                previous_path = os.environ.get('PATH', '')
                candidate = None
                report = {'ok': False, 'evidence': [{'command': 'preflight runner', 'rc': 1,
                          'tail': 'runner ended without a report; retained evidence in %s' % cd}]}
                try:
                    candidate = Supervisor(cd / 'config.json')
                    report['cleanup'] = candidate.finish_preflight(cd)
                except (SupervisorError, OSError, ValueError) as e:
                    report['cleanup'] = redact('cleanup deferred; evidence retained: %s' % e)
                finally:
                    if candidate:
                        candidate.close()
                    os.environ['PATH'] = previous_path
                write_json(cd / 'report.json', report)
            current = self._requested_config and self._requested_config.digest == active['digest']
            if report.get('ok') is True and current:
                if self.live_jobs() or self.running_checks():
                    return False
                try:
                    for row in self.db.execute("SELECT * FROM checks WHERE state='finished'").fetchall():
                        self.close_check(dict(row), 'abandoned')
                    if self.cfg.private_data:
                        for task in self.tasks():
                            for path in (task.get('build_worktree'), task.get('review_worktree')):
                                if path and Path(path).is_dir():
                                    self.unmount_private_data(task, path)
                except (SupervisorError, OSError) as e:
                    report['ok'] = False
                    report['evidence'].append({'command': 'environment transition', 'rc': 1, 'tail': redact(e)})
                    write_json(cd / 'report.json', report)
            if report.get('ok') is not True:
                with self.tx(immediate=True):
                    self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                                    ('environment_rejected', active['digest']))
                    self.db.execute('DELETE FROM settings WHERE key=?', ('environment_preflight',))
                    self.event(None, supervisor_event('health', 'environment preflight failed; previous settings remain; report: %s' % (cd / 'report.json')))
            else:
                if current:
                    self.apply_environment(active['environment'])
                    self.set_setting('environment_accepted', json.dumps(active['environment']))
                    self.event(None, 'environment preflight passed; settings applied; report: %s' % (cd / 'report.json'))
                self.db.execute('DELETE FROM settings WHERE key=?', ('environment_preflight',))
                self._commit()
        desired = self._requested_config
        if desired and desired.environment() != self.cfg.environment() and self.setting('environment_rejected') != desired.digest:
            if self.machine_admission(record=True)['deferred']:
                return False
            proposed = dict(self.cfg.raw, **desired.environment())
            cd = self.new_preflight(Config(self.cfg.path, json.dumps(proposed).encode()))
            active = {'check_dir': str(cd), 'digest': desired.digest, 'environment': desired.environment(),
                      'pid': None, 'proc_start': None, 'created_at': now()}
            self.set_setting('environment_preflight', json.dumps(active))
            env = child_env()
            env['PATH'] = self._service_path
            try:
                with open(cd / 'runner.log', 'ab') as log:
                    p = subprocess.Popen([sys.executable, str(SCRIPT), '_preflight', '--check-dir', str(cd)],
                                         cwd=str(self.state_dir), env=env, stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                self.check_children[p.pid] = p
                active.update(pid=p.pid, proc_start=proc_start(p.pid))
                self.set_setting('environment_preflight', json.dumps(active))
            except OSError as e:
                write_json(cd / 'report.json', {'ok': False, 'evidence': [
                    {'command': 'preflight launch', 'rc': 127, 'tail': redact(e)}]})
            self._environment_waiting = True
            return False
        self._environment_waiting = False
        return True

    def new_preflight(self, config):
        folder = self.state_dir / 'preflight'
        folder.mkdir(parents=True, exist_ok=True)
        cd = folder / ('%d-%s' % (time.time_ns(), config.digest[:12]))
        cd.mkdir()
        write_json(cd / 'config.json', config.raw)
        return cd

    def finish_preflight(self, cd):
        tree = read_json(Path(cd) / 'tree.json')
        if not tree or not Path(tree['path']).exists():
            return 'no worktree remains'
        try:
            remove_private_mount(tree['path'], self.cfg.private_data)
            try:
                cleared = self.clear_build_output(tree['path'])
            except (SupervisorError, OSError) as e:
                cleared = {'removed': [], 'kept': 'clean failed: %s' % clip(str(e), 300)}
            output = self.build_output_message(tree['path'], cleared)
            rc, out, err = self.guard_call('register', '--path', tree['path'], '--disposable')
            if rc:
                raise SupervisorError('guard register failed: %s' % (err or out))
            rc, out, err = self.guard_call('finish', '--path', tree['path'], '--reason', 'environment preflight finished')
            return redact('%src=%s; %s; tree %s' % (output + '; ' if output else '', rc, (out or err).strip(),
                           'retained' if Path(tree['path']).exists() else 'removed'))
        except (SupervisorError, OSError) as e:
            return redact('cleanup deferred; tree retained: %s' % e)

    def preflight(self, cd, as_check=False):
        cd = Path(cd)
        report = {'ok': False, 'evidence': [], 'at': now()}
        try:
            sha = self.fetch()
            name = '%s-preflight-%s' % (self.cfg.project, cd.name)
            wt = str(self.cfg.worktree_root / name)
            write_json(cd / 'tree.json', {'path': wt, 'sha': sha})
            rc, out, err = self.guard_call('create', '--repo', str(self.cfg.repo), '--path', wt,
                                          '--branch', 'autopilot/' + name, '--base', sha,
                                          '--owner', self.cfg.owner, '--task', 'preflight')
            if rc or not Path(wt).is_dir():
                raise SupervisorError('guard create failed (%s): %s' % (rc, err or out))
            if self.git(wt, 'rev-parse', 'HEAD').strip() != sha:
                raise SupervisorError('preflight tree is not at fetched main %s' % sha)
            self.prepare_private_data(wt, scoped=False)
            commands = self.check_commands(wt) or [[sys.executable, '-c', 'pass']]
            sandbox = None if as_check else self.preflight_sandbox(wt)
            write_json(cd / 'meta.json', {'cwd': wt, 'commands': commands, 'timeout': self.cfg.check_timeout,
                                          'kill_grace': self.cfg.kill_grace, 'sandbox': sandbox,
                                          'environment': self.check_environment() if as_check else None,
                                          'host_guard': str(hostguard.install(cd / 'hostguard')) if self.cfg.host_guard else None})
            cmd_check(cd)
            report.update(read_json(cd / 'result.json'))
            report['sha'] = sha
            if self.git(wt, 'rev-parse', 'HEAD').strip() != sha or self.git(
                    wt, 'status', '--porcelain', '--untracked-files=no').strip():
                report['ok'] = False
                report['evidence'].append({'command': 'post-check tree verification', 'rc': 1,
                                           'tail': 'checks modified tracked files or HEAD'})
        except (SupervisorError, OSError, ValueError, RuntimeError) as e:
            report['ok'] = False
            report['evidence'].append({'command': 'preflight setup or runner', 'rc': 1, 'tail': redact(e)[-3000:]})
        finally:
            report['cleanup'] = self.finish_preflight(cd)
            write_json(cd / 'report.json', report)
        return report

    def preflight_sandbox(self, wt):
        provider = self.cfg.providers.get('codex')
        if not provider:
            raise SupervisorError('preflight requires a Codex sandbox executable; no model session is started')
        argv = [provider['executable'], 'sandbox', '-C', wt]
        if self.cfg.private_data:
            argv += ['-c', 'permissions.autopilot_private=' + self.private_profile('read', False),
                     '-P', 'autopilot_private']
        else:
            argv += ['-P', ':workspace']
        return argv + ['--']

    def private_build_needs_network(self, task, kind):
        data = self.cfg.private_data
        if not data or kind != 'build' or not task:
            return False
        return any(task['id'].startswith(prefix) or any(path.startswith(prefix) for path in task['owned_paths'])
                   for prefix in data.get('network_for', []))

    def private_profile(self, access, network):
        return ('{extends=":workspace", filesystem={%s=%s}, network={enabled=%s}}'
                % (json.dumps(self.cfg.private_data['path']), json.dumps(access), 'true' if network else 'false'))

    def sync_tasks(self, tasks, order=None, rejected=None):
        rejected = self.tasks_rejected() if rejected is None else rejected
        for i, t in zip(order or range(len(tasks)), tasks):
            existing = self.task(t['id'])
            preference = self.setting('provider_preference:' + t['id'])
            fields = dict(ord=i, title=t['title'], provider=t['provider'], depends_on=t['depends_on'],
                          owned_paths=t['owned_paths'], acceptance=t['acceptance'])
            if existing is None:
                self.db.execute('INSERT INTO tasks(id, state, updated_at) VALUES (?, ?, ?)', (t['id'], 'queued', now()))
                self._commit()
                self.upd(t['id'], **fields)
                self.event(t['id'], 'task added')
            elif rejection_held(existing):
                self.upd(t['id'], state='queued', hold_reason=(rejected.get(t['id']) or {}).get('hold'), question=None, **fields)
                self.event(t['id'], 'tasks file fixed rejected task %s -> queued' % t['id'])
            elif task_unstarted(existing, preference):
                self.upd(t['id'], **fields)
            else:
                changed = ignored_definition_change(existing, fields, preference)
                if changed:
                    self.event(t['id'], 'definition change ignored for started task: %s' % changed)
            priority = t.get('priority')
            if (existing or {}).get('priority') != priority:
                self.db.execute('UPDATE tasks SET priority=? WHERE id=?', (priority, t['id']))
                self.event(t['id'], 'operator priority %s' % ('cleared' if priority is None else 'set to %d' % priority))
        self.lint_dependencies(tasks)
        self.lint_human_verification(tasks)

    def lint_dependencies(self, tasks):
        for tid, message in dependency_warnings(tasks):
            self.event(tid, message)


    def live_jobs(self, provider=None):
        q = 'SELECT * FROM jobs WHERE state IN (%s)' % ','.join('?' * len(LIVE_JOB_STATES))
        args = list(LIVE_JOB_STATES)
        if provider:
            q += ' AND provider=?'
            args.append(provider)
        return [dict(r) for r in self.db.execute(q, args).fetchall()]

    def deps_done(self, task):
        dependency = task.get('candidate_dependency')
        if dependency:
            source = self.task(dependency['task'])
            if not source or source['state'] != 'superseded' or source['candidate_sha'] != dependency['sha'] \
                    or source['base_sha'] != dependency['base'] or task['id'] not in source['superseded_by']:
                return False
        rejected = self.tasks_rejected() if task['depends_on'] else {}
        for d in task['depends_on'] or []:
            t = self.task(d)
            if d in rejected or not self.dependency_done(t, set()):
                return False
        return True

    def dependency_done(self, task, seen):
        if not task or task['id'] in seen:
            return False
        if task['state'] == 'done':
            return True
        if task['state'] != 'superseded' or not task.get('superseded_by'):
            return False
        return all(self.dependency_done(self.task(tid), seen | {task['id']}) for tid in task['superseded_by'])

    def required_tools(self):
        game = [self.cfg.npm, self.cfg.game_check[0]] if self.cfg.game_check else []
        tools = [self.cfg.git] + game + [c[0] for c in self.cfg.checks]
        return list(dict.fromkeys(str(t) for t in tools))

    def toolchain_problems(self):
        env = child_env()
        problems = []
        for tool in self.required_tools():
            if not shutil.which(tool, path=env.get('PATH')):
                problems.append('%s not found on PATH %s' % (tool, env.get('PATH')))
                continue
            rc, out, err = run_cmd([tool, '--version'], cwd=str(self.state_dir), env=env, timeout=60)
            if rc != 0:
                problems.append('`%s --version` failed (rc %s): %s' % (tool, rc, clip(err or out, 300).strip()))
        return problems

    def toolchain_ready(self):
        t = now()
        if self._toolchain is None or t >= self._toolchain[0]:
            problems = self.toolchain_problems()
            self._toolchain = (t + (60 if problems else self.cfg.infra_cooldown), problems)
        problems = self._toolchain[1]
        question = self.setting('toolchain_question')
        if problems:
            q = ('Supervisor checks cannot run: %s. Install the tool or add its directory to tool_paths in the '
                 'autopilot config, then restart the service. Dispatch and integration are held; no attempts are used.'
                 % '; '.join(problems))
            if question != q:
                self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)', ('toolchain_question', q))
                self.event(None, supervisor_event('blocked', q))
            return False
        if question:
            self.db.execute('DELETE FROM settings WHERE key=?', ('toolchain_question',))
            self.event(None, 'toolchain restored; dispatch and integration resumed')
        return True

    def environment_failure(self, evidence):
        if not evidence or evidence[-1].get('rc') != 127:
            return False
        self._toolchain = None
        return not self.toolchain_ready()
