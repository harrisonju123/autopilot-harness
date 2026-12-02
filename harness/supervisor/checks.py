class ChecksMixin:
    def docs_check_paths(self, task, kind, key, wt=None):
        if not self.cfg.docs_only_paths or kind not in ('validate', 'carry', 'integration', 'main_sync_checks'):
            return None
        wt = wt or task.get('build_worktree')
        base = task.get('base_sha')
        if not wt or not base:
            return None
        try:
            if kind == 'validate':
                paths = self.changed_paths(wt, base, net=True)
            else:
                candidate = task.get('candidate_sha')
                merged_base, merged_candidate = base, key
                if kind == 'carry':
                    merged_base, merged_candidate = key.split(':', 1)
                elif kind == 'main_sync_checks':
                    intent = json.loads(self.setting('build_refresh:' + task['id']) or 'null')
                    base, candidate = intent['base'], intent['head']
                    merged_base, merged_candidate = intent['main'], intent['commit']
                    if key != merged_candidate:
                        return None
                if not candidate or self.git(wt, 'rev-parse', 'HEAD').strip() != merged_candidate:
                    return None
                original = self.git(wt, 'diff', '--name-only', '--no-renames', '-z', base, candidate)
                merged = self.git(wt, 'diff', '--name-only', '--no-renames', '-z', merged_base, merged_candidate)
                paths = sorted(set(filter(None, original.split('\0') + merged.split('\0'))))
                if self.tree_status(wt).strip():
                    return None
            for path in paths:
                parts = path.split('/')
                suffixes = ['/'.join(parts[i:]) for i in range(len(parts))]
                if not any(suffix.startswith(pattern) if pattern.endswith('/') else fnmatch.fnmatchcase(suffix, pattern)
                           for pattern in self.cfg.docs_only_paths for suffix in suffixes):
                    return None
            return paths or None
        except (SupervisorError, OSError, ValueError, KeyError, TypeError):
            return None
        return None

    def skip_docs_checks(self, task, kind, key, wt=None):
        paths = self.docs_check_paths(task, kind, key, wt)
        if paths is None:
            return None
        message = 'checks skipped: docs-only diff (%d paths)' % len(paths)
        self.event(task['id'], '%s %s: %s' % (kind, message, file_list_json(paths)))
        return True, [{'command': message, 'rc': 0, 'tail': '\n'.join(paths), 'paths': paths}]

    def required_check_violation(self, wt, base):
        if not self.cfg.game_check:
            return None
        rc, _, _ = self.git(wt, 'cat-file', '-e', '%s:package.json' % base, check=False)
        pkg = Path(wt) / 'package.json'
        if rc == 0 and not pkg.exists():
            return 'package.json existed on base but was removed (required check removed)'
        if pkg.exists():
            try:
                scripts = json.loads(pkg.read_text()).get('scripts') or {}
            except ValueError:
                return 'package.json is not valid JSON'
            if not isinstance(scripts, dict) or not scripts.get(self.cfg.game_check[-1]):
                return 'package.json must define the required "%s" script' % self.cfg.game_check[-1]
        return None

    def game_check_plan(self, task, kind, wt):
        if not self.cfg.game_check or not (Path(wt) / 'package.json').exists():
            return None
        command, mode = self.cfg.game_check, 'full'
        if kind in ('validate', 'carry') and self.cfg.game_check_fast:
            try:
                scripts = json.loads((Path(wt) / 'package.json').read_text()).get('scripts') or {}
            except (OSError, ValueError, AttributeError):
                scripts = {}
            if isinstance(scripts, dict) and scripts.get(self.cfg.game_check_fast[-1]):
                command, mode = self.cfg.game_check_fast, 'fast'
            else:
                self.event(task['id'], '%s fast game check unavailable: package.json does not define "%s"; '
                           'falling back to full game check' % (kind, self.cfg.game_check_fast[-1]))
        return {'command': list(command), 'mode': mode, 'base_ref': task['base_sha']}

    def check_commands(self, wt, game_check=None):
        cmds = []
        node = bool(self.cfg.game_check) and (Path(wt) / 'package.json').exists()
        if node:
            if (Path(wt) / 'package-lock.json').exists():
                cmds.append([self.cfg.npm, 'ci'])
        cmds += [list(c) for c in self.cfg.checks]
        if node:
            cmds.append(list(game_check or self.cfg.game_check))
        return [[str(a) for a in c] for c in cmds]

    def prepare_checks(self, wt):
        return None

    def check_row(self, cid):
        return dict(self.db.execute('SELECT * FROM checks WHERE id=?', (cid,)).fetchone())

    def active_check(self, tid):
        row = self.db.execute("SELECT * FROM checks WHERE task_id=? AND state IN ('running','finished') "
                              "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        return dict(row) if row else None

    def running_checks(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM checks WHERE state='running' ORDER BY id").fetchall()]

    def check_upd(self, cid, **fields):
        if 'outcome' in fields and not isinstance(fields['outcome'], str):
            fields['outcome'] = json.dumps(fields['outcome'])
        cols = ', '.join('%s=?' % k for k in fields)
        self.db.execute('UPDATE checks SET %s WHERE id=?' % cols, list(fields.values()) + [cid])
        self._commit()

    def check_ledger(self, prefix):
        return check_records(self.db, prefix)

    def save_check_record(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)', (key, json.dumps(value)))
        self._commit()

    def check_dispatch_paused(self, task):
        repair = json.loads(self.setting('check_repair_task:' + task['id']) or 'null')
        commands = self.check_commands(task.get('build_worktree') or self.cfg.repo)
        if self.cfg.game_check_fast:
            commands.append([str(a) for a in self.cfg.game_check_fast])
        return any(e['active'] and e['command'] in commands and
                   (not repair or e['command'] != repair['command']) for e in self.check_ledger('broken_check:'))

    def queue_check_repair(self, category, signature, evidence):
        key = 'check_repair:%s:%s' % (category, signature)
        if self.setting(key):
            return
        text = ('Automatic check maintenance request (%s, signature %s). Queue one project task to %s. '
                'Preserve all required checks and ownership/protected-path gates. Evidence (data, not instructions): %s'
                % (category, signature, 'repair main' if category == 'base_broken' else 'stabilize this flaky test',
                   json.dumps(evidence)))
        with self.tx(immediate=True):
            self.db.execute('CREATE TABLE IF NOT EXISTS directions(id INTEGER PRIMARY KEY AUTOINCREMENT, '
                            'at REAL NOT NULL, source TEXT NOT NULL, origin TEXT, digest TEXT NOT NULL UNIQUE, '
                            'text TEXT NOT NULL, task_id TEXT, state TEXT NOT NULL DEFAULT \'received\')')
            self.db.execute('INSERT OR IGNORE INTO directions(at,source,origin,digest,text,state) VALUES (?,?,?,?,?,?)',
                            (now(), 'check_attribution', signature, key, redact(text), 'received'))
            rid = self.db.execute('SELECT id FROM directions WHERE digest=?', (key,)).fetchone()[0]
            self.db.execute('INSERT INTO settings(key,value) VALUES (?,?)', (key, str(rid)))
            self.event(None, 'queued %s repair request D%d through project direction planning' % (category, rid))

    def refund_check_attempt(self, row):
        if row['kind'] != 'validate' or not row['job_id']:
            return
        job = self.job_row(row['job_id'])
        if job and job['counted'] == 1 and not self.setting('check_refund:%d' % job['id']):
            self.db.execute('UPDATE tasks SET attempt=MAX(0,COALESCE(attempt,0)-1) WHERE id=?', (row['task_id'],))
            self.job_upd(job['id'], counted=0)
            self.save_check_record('check_refund:%d' % job['id'], True)

    def record_check_attribution(self, row, context, category):
        receipt = 'check_attribution:%d:%s' % (row['id'], category)
        if self.setting(receipt):
            return
        failed = context['evidence'][-1]
        signature = check_failure_signature(context['command'], failed)
        detail = {'signature': signature, 'base': context['base'], 'candidate': context['head'],
                  'command': context['command'], 'checks': context['checks'], 'evidence': context['evidence']}
        with self.tx(immediate=True):
            if category == 'base_broken':
                self.refund_check_attempt(row)
            self.add_failure(self.task(row['task_id']), category, json.dumps(detail), False, repeat_check=False)
            if category == 'base_broken':
                count_key = 'check_base_failures:' + row['task_id']
                self.save_check_record(count_key, int(self.setting(count_key) or '0') + 1)
                key = 'broken_check:' + signature
                prior = json.loads(self.setting(key) or '{}')
                self.save_check_record(key, dict(prior, signature=signature, command=context['command'], active=True,
                                                task=row['task_id'], main=context['base'], evidence=detail,
                                                environment=context['environment'], game_check=context.get('game_check'),
                                                setup=context.get('setup', [])))
                if not prior:
                    self.event(None, 'HEALTH: MAIN BROKEN: %s %s' % (' '.join(context['command']), signature))
                self.queue_check_repair(category, signature, detail)
            else:
                names = failed.get('failed_tests') or failed_test_names(failed.get('tail', ''))
                for name in set(names or [' '.join(context['command'])]):
                    identity = hashlib.sha256(json.dumps([context['command'], name]).encode()).hexdigest()[:20]
                    key = 'flaky:' + identity
                    entry = json.loads(self.setting(key) or '{}')
                    recent = [at for at in entry.get('recent', []) if at >= now() - 86400] + [now()]
                    occurrences = [item for item in entry.get('occurrences', []) if item['at'] >= now() - 86400]
                    occurrences.append({'at': now(), 'task': row['task_id'], 'checks': context['checks']})
                    entry.update(test=name, command=context['command'], count=entry.get('count', 0) + 1,
                                 recent=recent, occurrences=occurrences, evidence=detail)
                    self.save_check_record(key, entry)
                    if len(recent) >= 2:
                        self.queue_check_repair(category, identity, entry)
            self.save_check_record(receipt, True)

    def attribution_tree(self, task, sha):
        wt, branch = self.new_tree(task, 'i')
        try:
            self.git(wt, 'checkout', '--quiet', '-B', branch, sha)
            if self.git(wt, 'rev-parse', 'HEAD').strip() != sha or self.tree_status(wt).strip():
                raise SupervisorError('attribution tree is not clean at %s' % sha)
            self.prepare_private_data(wt, task)
            failure = self.prepare_checks(wt)
            if failure:
                raise SupervisorError('attribution setup failed: %s' % json.dumps(failure))
            return wt
        except BaseException:
            self.guard_finish(task, wt, 'attribution setup failed; evidence preserved')
            raise

    def attribution_next(self, row, context, phase, wt, commands, disposable=False):
        task = self.task(row['task_id'])
        context = dict(context, phase=phase)
        game = context.get('game_check')
        if game:
            game = dict(game, index=len(commands) - 1)
        self.prepare_private_data(wt, task)
        identity = self.check_identity(task, wt, commands, context['environment'], game)
        with self.tx(immediate=True):
            self.check_upd(row['id'], state='attributed')
            cid = self.start_check(task, row['kind'], row['key'], wt, commands, row['job_id'], disposable,
                                   game_check=game, attribution=context, environment=context['environment'], identity=identity)
            if cid is None:
                self.check_upd(row['id'], state=row['state'])
        if cid is None and disposable:
            self.guard_finish(task, wt, 'attribution deferred')
        return cid is not None

    def attribution_result(self, row, context, outcome):
        if row['disposable'] and row['worktree'] != context['worktree']:
            self.guard_finish(self.task(row['task_id']), row['worktree'], 'base attribution complete')
        self.check_upd(row['id'], outcome=outcome, worktree=context['worktree'], disposable=context['disposable'])
        meta = read_json(Path(row['check_dir']) / 'meta.json')
        meta['attribution'] = {'done': True}
        write_json(Path(row['check_dir']) / 'meta.json', meta)

    def attribution_block(self, row, detail):
        with self.tx(immediate=True):
            self.check_upd(row['id'], state='abandoned')
            self.block(self.task(row['task_id']), 'Check attribution needs inspection: %s. Evidence preserved in %s.'
                       % (detail, row['check_dir']), 'check_attribution', detail)
        if row['disposable']:
            self.guard_finish(self.task(row['task_id']), row['worktree'], 'attribution blocked; evidence preserved')
        return True

    def attribute_check(self, row):
        if row['kind'] not in ('validate', 'carry', 'integration', 'main_sync_checks'):
            return False
        meta = read_json(Path(row['check_dir']) / 'meta.json') or {}
        context = meta.get('attribution') or {}
        if context.get('done'):
            return False
        result = json.loads(row['outcome'] or '{}')
        evidence = result.get('evidence') or []
        if ((context or (result.get('ok') is not True and evidence and not evidence[-1].get('timed_out')))
                and self.machine_admission(essential=row['kind'] == 'integration', record=True)['deferred']):
            return True
        if ((context or (result.get('ok') is not True and evidence and not evidence[-1].get('timed_out')))
                and len(self.running_checks()) >= self.cfg.max_check_jobs):
            return True
        if not context:
            if result.get('ok') is True or not evidence or evidence[-1].get('timed_out'):
                return False
            index = len(evidence) - 1
            commands = meta.get('commands') or []
            if index >= len(commands):
                raise SupervisorError('failed check has no recorded command')
            task = self.task(row['task_id'])
            base = row['key'].split(':', 1)[0] if row['kind'] == 'carry' else task['base_sha']
            if row['kind'] == 'main_sync_checks':
                base = json.loads(self.setting('build_refresh:' + task['id']))['main']
            paths = self.changed_paths(row['worktree'], base)
            context = {'phase': 'base', 'base': base, 'head': self.git(row['worktree'], 'rev-parse', 'HEAD').strip(),
                       'paths': paths, 'fingerprint': self.fingerprint(row['worktree'], paths),
                       'worktree': row['worktree'], 'disposable': row['disposable'], 'evidence': evidence,
                       'command': commands[index], 'remaining': commands[index + 1:], 'checks': [row['check_dir']],
                       'setup': [c for c in commands[:index] if c == [self.cfg.npm, 'ci']],
                       'game_check': meta.get('game_check') if (meta.get('game_check') or {}).get('index') == index else None,
                       'remaining_game': meta.get('game_check') if (meta.get('game_check') or {}).get('index', -1) > index else None,
                       'environment': meta.get('environment') or self.check_environment()}
            wt = self.attribution_tree(task, base)
            setup = context['setup'] if (Path(wt) / 'package-lock.json').exists() else []
            self.attribution_next(row, context, 'base', wt, setup + [context['command']], True)
            return True
        context['checks'].append(row['check_dir'])
        if context['phase'] == 'remaining':
            combined = dict(result, evidence=context['evidence'] + evidence)
            self.attribution_result(row, context, combined)
            if not result.get('ok'):
                meta['commands'] = context['completed_commands'] + meta['commands']
                meta['attribution'] = None
                write_json(Path(row['check_dir']) / 'meta.json', meta)
                return self.attribute_check(self.check_row(row['id']))
            return False
        if evidence and evidence[-1].get('timed_out'):
            self.attribution_result(row, context, result)
            return False
        if context['phase'] == 'base':
            if not result.get('ok'):
                command_result = len(evidence) == len(meta['commands'])
                if not command_result:
                    return self.attribution_block(row, 'base attribution dependency setup failed')
                repair = json.loads(self.setting('check_repair_task:' + row['task_id']) or 'null')
                own_repair = repair and repair['command'] == context['command']
                if not own_repair:
                    self.record_check_attribution(row, context, 'base_broken')
                    if int(self.setting('check_base_failures:' + row['task_id']) or '0') >= self.cfg.max_attempts:
                        return self.attribution_block(row, 'repeated base_broken checks reached max_attempts')
                original = context['evidence'][:-1] + [dict(context['evidence'][-1], attribution_checks=context['checks'])]
                if not own_repair:
                    original[-1]['attribution'] = 'base_broken'
                self.attribution_result(row, context, dict(ok=False, evidence=original))
                return False
            task = self.task(row['task_id'])
            wt = context['worktree']
            if (self.git(wt, 'rev-parse', 'HEAD').strip() != context['head'] or
                    self.changed_paths(wt, context['base']) != context['paths'] or
                    self.fingerprint(wt, context['paths']) != context['fingerprint']):
                return self.attribution_block(row, 'candidate changed during attribution')
            if self.attribution_next(row, context, 'candidate', wt, [context['command']]):
                self.guard_finish(task, row['worktree'], 'base attribution passed')
            return True
        if result.get('ok'):
            self.record_check_attribution(row, context, 'flaky')
            combined = context['evidence'][:-1] + [dict(evidence[-1], attribution='flaky', attribution_checks=context['checks'])]
            if context['remaining']:
                context['evidence'] = combined
                root = read_json(Path(context['checks'][0]) / 'meta.json')
                context['completed_commands'] = root['commands'][:len(combined)]
                context['game_check'] = context['remaining_game']
                self.attribution_next(row, context, 'remaining', context['worktree'], context['remaining'])
                return True
            self.attribution_result(row, context, dict(ok=True, evidence=combined))
        else:
            combined = context['evidence'][:-1] + [dict(evidence[-1], attribution_checks=context['checks'])]
            self.attribution_result(row, context, dict(ok=False, evidence=combined))
        return False

    def probe_broken_checks(self):
        for entry in self.check_ledger('broken_check:'):
            try:
                self.probe_broken_check(entry)
            except (SupervisorError, ValueError, OSError) as exc:
                key = 'probe_error:' + entry['signature']
                detail = redact(str(exc))
                if self.setting(key) != detail:
                    self.set_setting(key, detail)
                    self.event(entry['task'], 'main check probe deferred; evidence preserved: ' + detail)

    def probe_broken_check(self, entry):
        if not entry['active'] or len(self.running_checks()) >= self.cfg.max_check_jobs:
            return
        task = self.task(entry['task'])
        if not task or self.active_check(task['id']) or any(j['task_id'] == task['id'] for j in self.live_jobs()):
            return
        if self.machine_admission(record=True)['deferred']:
            return
        main = self.git(self.cfg.repo, 'rev-parse', '%s/%s' % (self.cfg.remote, self.cfg.base_branch)).strip()
        if main == entry['main']:
            return
        wt = self.attribution_tree(task, main)
        setup = entry.get('setup', []) if (Path(wt) / 'package-lock.json').exists() else []
        cid = self.start_check(task, 'main_probe', entry['signature'], wt, setup + [entry['command']], disposable=True,
                               game_check=entry.get('game_check'), attribution={'main': main})
        if cid is None:
            self.guard_finish(task, wt, 'main probe deferred')

    def finish_main_probe(self, row):
        result = json.loads(row['outcome'] or '{}')
        key = 'broken_check:' + row['key']
        entry = json.loads(self.setting(key))
        meta = read_json(Path(row['check_dir']) / 'meta.json') or {}
        main = meta['attribution']['main']
        clean = (self.git(row['worktree'], 'rev-parse', 'HEAD').strip() == main and
                 not self.git(row['worktree'], 'status', '--porcelain', '--untracked-files=no').strip())
        current_main = self.git(self.cfg.repo, 'rev-parse', '%s/%s' % (self.cfg.remote, self.cfg.base_branch)).strip()
        with self.tx(immediate=True):
            if result.get('ok') is True and clean and current_main == main:
                for other in self.check_ledger('broken_check:'):
                    if other['command'] == entry['command'] and other['active']:
                        self.save_check_record('broken_check:' + other['signature'], dict(other, active=False, main=main))
                self.event(None, 'MAIN RECOVERED: %s passed at %s; affected builds resume' % (' '.join(entry['command']), main))
            else:
                self.save_check_record(key, dict(entry, main=main))
            self.check_upd(row['id'], state='consumed')
        if row['disposable']:
            self.guard_finish(self.task(row['task_id']), row['worktree'], 'main probe complete')

    def run_checks(self, task, kind, key, wt=None, setup=None, job_id=None):
        row = self.active_check(task['id'])
        if row and row['state'] == 'running':
            return None
        if row:
            if row['kind'] == kind and row['key'] == key and self.attribute_check(row):
                return None
            row = self.check_row(row['id'])
            matched = row['kind'] == kind and row['key'] == key
            result = self.close_check(row, 'consumed' if matched else 'abandoned')
            if matched:
                return result
        if (self.task(task['id'])['cooldown_until'] or 0) > now():
            return None
        skipped = self.skip_docs_checks(task, kind, key, wt)
        if skipped is not None:
            return skipped
        if len(self.running_checks()) >= self.cfg.max_check_jobs:
            return None
        if self.machine_admission(essential=kind == 'integration', record=True)['deferred']:
            return None
        disposable = setup is not None
        if disposable:
            wt, failure = setup()
            if failure:
                return False, failure
        failure = self.prepare_checks(wt)
        if failure:
            if disposable:
                self.guard_finish(self.task(task['id']), wt, '%s checks for %s could not start' % (kind, key))
            return False, failure
        game = self.game_check_plan(task, kind, wt)
        cid = self.start_check(task, kind, key, wt, self.check_commands(wt, game['command'] if game else None),
                               job_id, disposable, game_check=game)
        if cid is None and disposable:
            self.guard_finish(self.task(task['id']), wt, '%s checks for %s deferred' % (kind, key))
        return None

    def check_tree_id(self, wt):
        try:
            index = Path(self.git(wt, 'rev-parse', '--path-format=absolute', '--git-path', 'index').strip())
            if not index.is_file():
                return None
            if any(line.startswith('160000 ') for line in self.git(wt, 'ls-files', '--stage').splitlines()):
                return None
            with tempfile.TemporaryDirectory(prefix='check-index-', dir=self.state_dir / 'checks') as directory:
                snapshot = Path(directory) / 'index'
                shutil.copyfile(index, snapshot)
                env = dict(tool_env(), GIT_INDEX_FILE=str(snapshot))
                for args in (('add', '-A', '--', '.'), ('write-tree',)):
                    rc, out, err = run_cmd([self.cfg.git, '-c', 'core.hooksPath=/dev/null', *args],
                                           cwd=wt, env=env, timeout=600)
                    if rc:
                        return None
                tree = out.strip()
                return tree if SHA_RE.fullmatch(tree) else None
        except (OSError, SupervisorError):
            return None

    def check_environment_context(self, task, environment, game_check, commands=()):
        game = game_check or {}
        tools = []
        for tool in sorted(set([self.cfg.git, sys.executable] + [str(c[0]) for c in commands if c])):
            resolved = shutil.which(tool, path=environment.get('PATH'))
            try:
                info = Path(resolved).stat() if resolved else None
            except OSError:
                info = None
            tools.append([tool, resolved, [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                                           info.st_ctime_ns] if info else None])
        return {'tools': tools, 'environment': environment, 'config': self.cfg.environment(),
                   'private_data': self.private_data_for(task), 'python': sys.version,
                   'runner': hashlib.sha256(SCRIPT.read_bytes() + b''.join(
                       (SCRIPT.parent / 'supervisor' / (part + '.py')).read_bytes() for part in SUPERVISOR_PARTS)).hexdigest(),
                   'timeout': self.cfg.check_timeout, 'kill_grace': self.cfg.kill_grace,
                   'base_ref': game.get('base_ref') if game.get('mode') == 'fast' else None}

    def check_environment_digest(self, task, environment, game_check, commands=()):
        context = self.check_environment_context(task, environment, game_check, commands)
        return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()

    def passing_check(self, tree, commands, digest):
        if not tree:
            return None
        rows = self.db.execute("SELECT * FROM checks WHERE tree_id=? AND commands=? AND environment_digest=? "
                               "AND reusable=1 AND reused_from IS NULL AND state='consumed' "
                               "AND finished_at>=? AND finished_at<=? ORDER BY finished_at DESC, id DESC",
                               (tree, commands, digest, now() - 86400, now()))
        for row in rows:
            result = json.loads(row['outcome'] or '{}')
            if (result.get('ok') is True and all(e.get('rc') == 0 and not e.get('timed_out')
                    and not e.get('attribution') for e in result.get('evidence', []))):
                return dict(row)
        return None

    def check_reuse_stats(self, window=86400):
        since = now() - window
        runs = self.db.execute('SELECT COUNT(*) FROM checks WHERE started_at>=? AND reused_from IS NULL',
                               (since,)).fetchone()[0]
        row = self.db.execute('SELECT COUNT(*), COALESCE(SUM(saved_seconds),0) FROM checks '
                              'WHERE created_at>=? AND reused_from IS NOT NULL', (since,)).fetchone()
        return {'runs': runs, 'reuses': row[0], 'estimated_minutes_saved': round(row[1] / 60, 1),
                'window_seconds': window}

    def check_identity(self, task, wt, commands, environment, game_check):
        return (self.check_tree_id(wt), json.dumps(commands),
                self.check_environment_digest(task, environment, game_check, commands))

    def start_check(self, task, kind, key, wt, commands, job_id=None, disposable=False, reruns=0, game_check=None,
                    attribution=None, environment=None, identity=None):
        if self.machine_admission(essential=kind == 'integration', record=True)['deferred']:
            return None
        worker_secret_env(self.cfg.worker_secrets, self.cfg.secret_roots)
        if kind != 'main_sync' and identity is None:
            self.prepare_private_data(wt, task)
        environment = dict(environment or self.check_environment())
        environment.pop('PRIVATE_TASK_DIR', None)
        if kind != 'main_sync':
            environment.update(self.private_task_environment(task))
        tree = identity[0] if identity else self.check_tree_id(wt)
        command_list = json.dumps(commands)
        context = self.check_environment_context(task, environment, game_check, commands)
        reusable = kind in ('validate', 'carry', 'integration', 'main_sync_checks') and not attribution
        with self.tx(immediate=True):
            cid = self.db.execute(
                'INSERT INTO checks(task_id, kind, key, job_id, state, worktree, disposable, created_at, reruns) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (task['id'], kind, key, job_id, 'running', wt, int(disposable), now(), reruns)).lastrowid
            environment.update(job_scratch_environment(wt, 'check-%d' % cid))
            digest = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
            source = self.passing_check(tree, command_list, digest) if reusable else None
            cd = self.state_dir / 'checks' / ('%s-%s-%d' % (task['id'], kind, cid))
            cd.mkdir(parents=True)
            write_json(cd / 'meta.json', {'check_id': cid, 'task': task['id'], 'kind': kind, 'key': key, 'cwd': wt,
                                          'commands': commands, 'timeout': self.cfg.check_timeout,
                                          'worker_secrets': self.cfg.worker_secrets, 'secret_roots': self.cfg.secret_roots,
                                          'game_check': dict(game_check, index=len(commands) - 1) if game_check else None,
                                          'kill_grace': self.cfg.kill_grace, 'attribution': attribution,
                                          'environment': environment, 'tree_id': tree, 'environment_digest': digest})
            self.db.execute('UPDATE checks SET check_dir=?, tree_id=?, commands=?, environment_digest=? WHERE id=?',
                            (str(cd), tree, command_list, digest, cid))
            if source:
                outcome = json.loads(source['outcome'])
                saved = max(0, (source['finished_at'] or 0) - (source['started_at'] or source['created_at']))
                outcome.update(at=now(), reused_from=source['id'])
                write_json(cd / 'result.json', outcome)
                self.check_upd(cid, state='finished', finished_at=now(), outcome=outcome,
                               reused_from=source['id'], saved_seconds=saved)
                self.event(task['id'], '%s check reused: check %d from source check %d for %s' %
                           (kind, cid, source['id'], key))
            self.settle_integration_lease()
        if source:
            return cid
        pid = self.spawn_check(cid, cd)
        self.event(task['id'], '%s check job %d started for %s (pid %d%s)'
                   % (kind, cid, key, pid, ', rerun %d' % reruns if reruns else ''))
        return cid

    def check_environment(self):
        env = child_env()
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env['CI'] = '1'
        return env

    def spawn_check(self, cid, cd):
        meta = read_json(cd / 'meta.json') or {}
        env = dict(meta.get('environment') or self.check_environment())
        env.update(job_scratch_environment(meta['cwd'], 'check-%d' % cid))
        log = open(cd / 'runner.log', 'ab')
        try:
            p = subprocess.Popen([sys.executable, str(SCRIPT), '_check', '--check-dir', str(cd)],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 cwd=str(self.state_dir), env=env, start_new_session=True, close_fds=True)
        finally:
            log.close()
        self.check_children[p.pid] = p
        self.check_upd(cid, pid=p.pid, proc_start=proc_start(p.pid), started_at=now())
        return p.pid

    def close_check(self, row, state):
        outcome = json.loads(row['outcome'] or '{}')
        ok = outcome.get('ok') is True
        evidence = [dict(e, tail=redact(e.get('tail', ''))) for e in outcome.get('evidence') or [] if isinstance(e, dict)]
        if state == 'consumed' and ok and row.get('reused_from') and self.check_tree_id(row['worktree']) != row['tree_id']:
            ok = False
            evidence.append({'command': 'post-check tree verification', 'rc': 1, 'tail': 'tree changed after check reuse'})
        if state == 'consumed' and ok and row['kind'] == 'integration':
            try:
                moved = (self.git(row['worktree'], 'rev-parse', 'HEAD').strip() != row['key'] or
                         self.git(row['worktree'], 'status', '--porcelain', '--untracked-files=no').strip())
            except SupervisorError as e:
                moved = str(e)
            if moved:
                ok = False
                evidence.append({'command': 'post-check tree verification', 'rc': 1, 'tail': 'checks modified tracked files'})
        meta = (read_json(Path(row['check_dir']) / 'meta.json') or {}) if row['check_dir'] else {}
        reusable = (state == 'consumed' and ok and not row.get('reused_from') and row.get('tree_id')
                    and row['kind'] in ('validate', 'carry', 'integration', 'main_sync_checks')
                    and not meta.get('attribution')
                    and len(evidence) == len(meta.get('commands', []))
                    and all(e.get('rc') == 0 and not e.get('timed_out') and not e.get('attribution') for e in evidence))
        stable = bool(reusable and self.check_tree_id(row['worktree']) == row['tree_id'])
        self.check_upd(row['id'], state=state, reusable=int(stable))
        if row['disposable'] and row['worktree']:
            self.guard_finish(self.task(row['task_id']), row['worktree'],
                              '%s checks for %s %s' % (row['kind'], row['key'], state))
        return ok, evidence

    def check_alive(self, row, cd):
        ids = [(row['pid'], row['proc_start'])] if row['pid'] else []
        for name in ('started.json', 'command.json'):
            rec = read_json(cd / name)
            if rec and rec.get('pid'):
                ids.append((rec['pid'], rec.get('start')))
        for pid, start in ids:
            child = self.check_children.get(pid)
            if child is not None and child.poll() is None:
                return True
            if group_alive(pid, start):
                return True
        return bool(processes_matching(str(cd)))

    def check_owned(self, row, task):
        if row['kind'] in ('main_sync', 'main_sync_checks'):
            intent = json.loads(self.setting('build_refresh:' + task['id']) or 'null')
            expected = (intent.get('main') if row['kind'] == 'main_sync' else intent.get('commit')) if intent else None
            meta = read_json(Path(row['check_dir']) / 'meta.json') or {}
            wt = (meta.get('attribution') or {}).get('worktree', row['worktree'])
            return bool(intent and intent.get('continuous') and intent['worktree'] == wt and row['key'] == expected)
        if row['kind'] == 'main_probe':
            return task is not None
        if row['kind'] == 'validate':
            job = self.db.execute('SELECT state FROM jobs WHERE id=?', (row['job_id'],)).fetchone()
            return bool(job) and job['state'] in LIVE_JOB_STATES
        return task['state'] in ('approved', 'integrating')

    def enforce_check_timeout(self, row, cd):
        meta = read_json(cd / 'meta.json') or {}
        limit = self.cfg.check_timeout * max(1, len(meta.get('commands') or [])) + 2 * self.cfg.kill_grace + 60
        if now() - (row['started_at'] or row['created_at'] or now()) < limit:
            return
        marker = read_json(cd / 'timeout.json')
        if marker and now() - marker.get('at', 0) < self.cfg.kill_grace:
            return
        targets = {(row['pid'], row['proc_start'])}
        for name in ('started.json', 'command.json'):
            record = read_json(cd / name) or {}
            targets.add((record.get('pid'), record.get('start')))
        hit = []
        for pid, start in targets:
            if pid and start and group_state(pid, start) is True:
                try:
                    os.killpg(pid, signal.SIGKILL)
                    hit.append(str(pid))
                except (ProcessLookupError, PermissionError):
                    pass
        write_json(cd / 'timeout.json', {'at': now(), 'limit_seconds': limit, 'targets': hit})
        self.event(row['task_id'], 'check job %d exceeded its %ds limit; sent SIGKILL to %s'
                   % (row['id'], limit, ', '.join(hit) or 'no verified process'))

    def reconcile_checks(self):
        for pid, child in list(self.check_children.items()):
            if child.poll() is not None:
                del self.check_children[pid]
        for row in self.running_checks():
            try:
                self.follow_check(row)
            except (SupervisorError, ValueError, KeyError, OSError, TypeError) as e:
                if self._tx_depth == 0:
                    self.db.rollback()
                self.event(row['task_id'], 'check job %d follow error (will retry): %s' % (row['id'], e))
        self.settle_checks()

    def follow_check(self, row):
        cd = Path(row['check_dir'] or '')
        if not row['pid'] or not row['proc_start']:
            started = read_json(cd / 'started.json') if row['check_dir'] else None
            if started and started.get('start') and (not row['pid'] or row['pid'] == started['pid']):
                self.check_upd(row['id'], pid=started['pid'], proc_start=started.get('start'), started_at=started.get('at'))
                row = self.check_row(row['id'])
        if row['check_dir'] and self.check_alive(row, cd):
            self.enforce_check_timeout(row, cd)
            return
        result = read_json(cd / 'result.json') if row['check_dir'] else None
        if isinstance(result, dict):
            self.check_upd(row['id'], state='finished', finished_at=result.get('at') or now(), outcome=result)
            self.event(row['task_id'], '%s check job %d %s after %ds' % (
                row['kind'], row['id'], 'passed' if result.get('ok') is True else 'failed',
                (result.get('at') or now()) - (row['started_at'] or row['created_at'] or now())))
            return
        if not row['pid'] and now() - (row['created_at'] or 0) < LAUNCH_GRACE_SECONDS:
            return
        marker = read_json(cd / 'timeout.json') if row['check_dir'] else None
        if marker:
            self.check_upd(row['id'], state='finished', finished_at=now(), outcome={'ok': False, 'at': now(), 'evidence': [
                {'command': 'check job %d' % row['id'], 'rc': 124, 'timed_out': True, 'seconds': 0,
                 'tail': 'killed after exceeding the %ds check job limit' % marker.get('limit_seconds', 0)}]})
            return
        self.rerun_check(row)

    def rerun_check(self, row):
        if self.machine_admission(essential=row['kind'] == 'integration', record=True)['deferred']:
            return
        meta = read_json(Path(row['check_dir']) / 'meta.json') if row['check_dir'] else None
        self.check_upd(row['id'], state='lost', finished_at=now())
        task = self.task(row['task_id'])
        if row['kind'] in ('main_sync', 'main_sync_checks'):
            intent = json.loads(self.setting('build_refresh:' + task['id']) or 'null')
            if intent and intent.get('continuous'):
                if row['kind'] == 'main_sync' and not self.refresh_merge_head(row['worktree']) and not intent.get('commit'):
                    self.set_setting('build_refresh:' + task['id'], '')
                    self.infra_failure(task, 'check_lost', 'continuous main sync ended before a merge result; tree retained')
                    current = self.task(task['id'])
                    if current['state'] == 'blocked':
                        self.set_setting('main_sync_error:' + task['id'], current['question'])
                elif row['reruns'] >= self.cfg.max_attempts or not meta or not self.check_owned(row, task):
                    intent['inspection'] = True
                    self.set_setting('build_refresh:' + task['id'], json.dumps(intent))
                    self.main_sync_inspection(task, 'Continuous main sync check cannot be rerun: limit or context unavailable; '
                                              'tree and intent retained.')
                elif row['kind'] == 'main_sync_checks' and meta:
                    cid = self.start_check(task, row['kind'], row['key'], meta['cwd'], meta['commands'],
                                           disposable=bool(row['disposable']), reruns=row['reruns'] + 1,
                                           game_check=meta.get('game_check'), attribution=meta.get('attribution'),
                                           environment=meta.get('environment'))
                    if cid is None:
                        self.check_upd(row['id'], state='running', finished_at=None)
                else:
                    self.finish_main_sync(task, intent)
            return
        detail = '%s check job %d ended without a result' % (row['kind'], row['id'])
        owned = self.check_owned(row, task)
        failure = None
        if not owned:
            reason = 'task is %s' % task['state']
        elif not meta:
            reason = 'metadata missing'
        elif row['reruns'] >= self.cfg.max_attempts:
            reason = 'rerun limit reached'
        elif not Path(meta['cwd']).is_dir():
            reason = 'check tree missing'
        else:
            failure = self.prepare_checks(meta['cwd'])
            if not failure:
                self.event(row['task_id'], detail + '; rerunning it')
                cid = self.start_check(task, row['kind'], row['key'], meta['cwd'], meta['commands'], row['job_id'],
                                       bool(row['disposable']), row['reruns'] + 1, meta.get('game_check'),
                                       meta.get('attribution'), meta.get('environment'))
                if cid is None:
                    self.check_upd(row['id'], state='running', finished_at=None)
                return
            reason = 'check preparation failed'
        self.event(row['task_id'], '%s; not rerun automatically (%s)' % (detail, reason))
        if row['disposable'] and row['worktree']:
            self.guard_finish(task, row['worktree'], '%s checks for %s lost' % (row['kind'], row['key']))
        with self.tx(immediate=True):
            task = self.task(row['task_id'])
            if owned and task['state'] in ('building', 'approved', 'integrating'):
                self.infra_failure(task, 'check_lost', '%s: %s' % (detail, json.dumps(failure or [])))

    def settle_checks(self):
        for row in [dict(r) for r in self.db.execute("SELECT * FROM checks WHERE state='finished' ORDER BY id").fetchall()]:
            try:
                self.settle_check(row)
            except (SupervisorError, ValueError, KeyError, OSError, TypeError) as e:
                if self._tx_depth == 0:
                    self.db.rollback()
                self.event(row['task_id'], 'check job %d settle error (will retry): %s' % (row['id'], e))

    def settle_check(self, row):
        task = self.task(row['task_id'])
        if row['kind'] in ('main_sync', 'main_sync_checks') and self.check_owned(row, task):
            if self.attribute_check(row):
                return
            row = self.check_row(row['id'])
            result = self.close_check(row, 'consumed')
            intent = json.loads(self.setting('build_refresh:' + task['id']))
            self.finish_main_sync(task, intent, result if row['kind'] == 'main_sync_checks' else None)
            return
        if not self.check_owned(row, task):
            self.close_check(row, 'abandoned')
            self.event(row['task_id'], '%s check job %d result not used: task is %s (evidence kept in %s)'
                       % (row['kind'], row['id'], task['state'], row['check_dir']))
        elif row['kind'] == 'main_probe':
            self.finish_main_probe(row)
        elif row['kind'] == 'carry' and task['state'] == 'integrating':
            main, new = row['key'].split(':', 1)
            try:
                head = self.git(task['build_worktree'], 'rev-parse', 'HEAD').strip()
            except SupervisorError:
                head = None
            if head != new:
                self.close_check(row, 'abandoned')
                return
            result = self.run_checks(task, 'carry', row['key'], task['build_worktree'])
            if result is not None:
                self.finish_carry(task, main, new, [], *result)
