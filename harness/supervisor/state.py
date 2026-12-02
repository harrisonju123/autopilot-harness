class StateMixin:
    def __init__(self, config_path, verbose=False):
        self.cfg = Config(config_path)
        self.verbose = verbose
        self.lock_fd = None
        self.children = {}
        self.check_children = {}
        self.db = None
        self._tx_depth = 0
        self._toolchain = None
        self._health_next = 0
        self._activity_next = 0
        self._service_path = os.environ.get('PATH', '')
        self._environment_started = False
        self._environment_waiting = False
        self._requested_config = copy.deepcopy(self.cfg)
        self._environment_config_seen = self.cfg.digest
        self._sync_next = 0
        self._config_seen = None
        self.restart_keys = None
        self.state_dir = self.cfg.state_dir
        self.capacity = capacity.Capacity(supervisor=self.state_dir, project=self.cfg.project)
        self._capacity_read_only = False
        self._feedback_cache = None
        prepend_path(self.cfg.tool_paths)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


    def open_db(self, create=False):
        dbfile = self.state_dir / 'autopilot.sqlite3'
        if not create and not dbfile.exists():
            raise SupervisorError('state not initialized; run init first (%s)' % dbfile)
        if create:
            os.umask(0o077)
            self.state_dir.mkdir(parents=True, exist_ok=True)
            (self.state_dir / 'jobs').mkdir(exist_ok=True)
            (self.state_dir / 'integration').mkdir(exist_ok=True)
            (self.state_dir / 'checks').mkdir(exist_ok=True)
        self.db = sqlite3.connect(str(dbfile), timeout=30)
        self.db.row_factory = sqlite3.Row
        if self.db.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'wal':
            self.db.execute('PRAGMA journal_mode=WAL')
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'tasks', 'jobs', 'providers', 'settings', 'events', 'lessons', 'followups', 'checks', 'lesson_occurrences', 'lesson_curation', 'interventions'} <= tables:
            self.db.executescript(SCHEMA_SQL + journal.SCHEMA)
        job_columns = (('counted', 'INTEGER DEFAULT 0'), ('process_errors', 'INTEGER DEFAULT 0'),
                       ('note', 'TEXT'), ('decision', 'TEXT'), ('activity_at', 'REAL'), ('activity_cpu', 'REAL'))
        task_columns = (('escalation', 'TEXT'), ('hold_reason', 'TEXT'),
                        ('superseded_by', "TEXT DEFAULT '[]'"), ('approved_at', 'REAL'), ('conflict', 'TEXT'),
                        ('punch_list', "TEXT DEFAULT '[]'"), ('review_history', "TEXT DEFAULT '[]'"),
                        ('split_plan', 'TEXT'), ('candidate_dependency', 'TEXT'), ('repair', 'TEXT'),
                        ('scope_extensions', "TEXT DEFAULT '[]'"), ('priority', 'INTEGER'), ('merge_order_at', 'REAL'))
        check_columns = (('tree_id', 'TEXT'), ('commands', 'TEXT'), ('environment_digest', 'TEXT'),
                         ('reused_from', 'INTEGER'), ('saved_seconds', 'REAL DEFAULT 0'),
                         ('reusable', 'INTEGER DEFAULT 0'))
        def migration_needed():
            for table, columns in (('jobs', job_columns), ('tasks', task_columns), ('checks', check_columns)):
                existing = {r[1] for r in self.db.execute('PRAGMA table_info(%s)' % table)}
                if any(col not in existing for col, _ in columns):
                    return True
            definition = self.db.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
            return (any("'%s'" % state not in definition for state in ('superseded', 'integrating'))
                    or self.db.execute("SELECT 1 FROM tasks WHERE state='approved' AND approved_at IS NULL LIMIT 1").fetchone()
                    or self.db.execute("SELECT 1 FROM tasks WHERE state='superseded' AND hold_reason IS NOT NULL LIMIT 1").fetchone()
                    or any(not self.db.execute('SELECT 1 FROM providers WHERE name=?', (name,)).fetchone()
                           for name in self.cfg.providers))
        if migration_needed():
            with self.tx(immediate=True):
                for table, columns in (('jobs', job_columns), ('tasks', task_columns), ('checks', check_columns)):
                    existing = {r[1] for r in self.db.execute('PRAGMA table_info(%s)' % table)}
                    for col, decl in columns:
                        if col not in existing:
                            self.db.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, col, decl))
                            if table == 'tasks' and col == 'merge_order_at':
                                self.db.execute("UPDATE tasks SET merge_order_at=COALESCE(approved_at, updated_at, 0) "
                                                "WHERE state IN ('approved','integrating')")
                definition = self.db.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
                missing = [state for state in ('superseded', 'integrating') if "'%s'" % state not in definition]
                if missing:
                    definition = definition.replace("'blocked'", "'blocked'," + ','.join("'%s'" % state for state in missing))
                    definition = re.sub(r'^CREATE TABLE (?:"tasks"|tasks)', 'CREATE TABLE tasks_migrating', definition)
                    objects = self.db.execute("SELECT sql FROM sqlite_master WHERE tbl_name='tasks' "
                                              "AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
                    self.db.execute(definition)
                    self.db.execute('INSERT INTO tasks_migrating SELECT * FROM tasks')
                    self.db.execute('DROP TABLE tasks')
                    self.db.execute('ALTER TABLE tasks_migrating RENAME TO tasks')
                    for obj in objects:
                        self.db.execute(obj[0])
                self.db.execute("UPDATE tasks SET approved_at=updated_at WHERE state='approved' AND approved_at IS NULL")
                self.db.execute("UPDATE tasks SET hold_reason=NULL WHERE state='superseded' AND hold_reason IS NOT NULL")
                for name in self.cfg.providers:
                    self.db.execute('INSERT OR IGNORE INTO providers(name) VALUES (?)', (name,))
        return self

    def _commit(self):
        if not self._tx_depth:
            self.db.commit()

    @contextlib.contextmanager
    def tx(self, immediate=False):

        if immediate and not self._tx_depth and not self.db.in_transaction:
            self.db.execute('BEGIN IMMEDIATE')
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if not self._tx_depth:
                self.db.rollback()
            raise
        self._tx_depth -= 1
        if not self._tx_depth:
            self.db.commit()

    def task(self, tid):
        row = self.db.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
        return self._decode(row) if row else None

    def tasks(self, where='1=1', args=()):
        rows = self.db.execute('SELECT * FROM tasks WHERE %s ORDER BY ord' % where, args).fetchall()
        return [self._decode(r) for r in rows]

    @staticmethod
    def _decode(row):
        d = dict(row)
        for k in JSON_FIELDS:
            if k in d and d[k] is not None:
                try:
                    d[k] = json.loads(d[k])
                except ValueError:
                    pass
        return d

    def upd(self, tid, expected_state=None, require_unheld=False, **fields):
        fields['updated_at'] = now()
        if 'state' in fields:
            assert fields['state'] in TASK_STATES, fields['state']
        cols, vals = [], []
        for k, v in fields.items():
            if k in JSON_FIELDS and v is not None:
                v = json.dumps(v)
            cols.append('%s=?' % k)
            vals.append(v)
        sql = 'UPDATE tasks SET %s WHERE id=?' % ', '.join(cols)
        vals.append(tid)
        if expected_state is not None:
            sql += ' AND state=?'
            vals.append(expected_state)
        if require_unheld:
            sql += ' AND hold_reason IS NULL'
        with self.tx():
            changed = self.db.execute(sql, vals).rowcount
            lease = self.lease_record()
            if changed and lease and lease['task'] == tid:
                self.settle_integration_lease()
        return changed == 1

    def claim_task(self, task, state):
        if self.main_sync_pending(task) or (state == 'building' and self.check_dispatch_paused(task)):
            return False
        expected = {'building': 'queued', 'reviewing': 'review_pending', 'integrating': task['state']}[state]
        if task['state'] != expected or (state == 'integrating' and expected not in ('approved', 'integrating')):
            return False
        sql = 'UPDATE tasks SET state=?, updated_at=? WHERE id=? AND state=? AND hold_reason IS NULL'
        args = [state, now(), task['id'], expected]
        if state == 'integrating':
            sql += ' AND COALESCE(approved_at, updated_at, 0)<=?'
            args.append(now() - self.cfg.integration_hold)
        else:
            sql += " AND NOT EXISTS (SELECT 1 FROM checks WHERE task_id=tasks.id AND state IN ('running','finished'))"
        changed = self.db.execute(sql, args).rowcount
        self._commit()
        return changed == 1

    def job_upd(self, jid, **fields):
        if 'outcome' in fields and not isinstance(fields['outcome'], str):
            fields['outcome'] = json.dumps(fields['outcome'])
        cols = ', '.join('%s=?' % k for k in fields)
        self.db.execute('UPDATE jobs SET %s WHERE id=?' % cols, list(fields.values()) + [jid])
        self._commit()

    def provider_row(self, name):
        return dict(self.db.execute('SELECT * FROM providers WHERE name=?', (name,)).fetchone())

    def setting(self, key, default=None):
        row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        with self.tx():
            self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)', (key, value))
            if key.startswith('build_refresh:') or key in ('paused', 'environment_preflight'):
                self.settle_integration_lease()

    def paused(self):
        return self._environment_waiting or bool(self.setting('environment_preflight')) or self.setting('paused') == '1'

    def event(self, tid, message):
        message = clip(message, 4000)
        self.db.execute('INSERT INTO events(at, task_id, message) VALUES (?,?,?)', (now(), tid, message))
        self._commit()
        line = '%s [%s] %s\n' % (iso(now()), tid or '-', message)
        try:
            with open(self.state_dir / 'supervisor.log', 'a') as f:
                f.write(line)
        except OSError:
            pass
        if self.verbose:
            sys.stdout.write(line)
            sys.stdout.flush()

    def add_failure(self, task, kind, detail, counted, repeat_check=True):
        with self.tx():
            failures = list(self.task(task['id']).get('failures') or [])
            previous = next((f for f in reversed(failures) if f['kind'] not in ('base_broken', 'flaky')), None)
            detail = clip(detail, 6000)
            failures.append({'at': iso(now()), 'kind': kind, 'counted': bool(counted),
                             'attempt': task.get('attempt'), 'detail': detail})
            task['failures'] = failures[-25:]
            self.upd(task['id'], failures=task['failures'])
            self.event(task['id'], 'failure %s: %s' % (kind, detail[:300]))
            if repeat_check and kind not in ('rate_limit', 'auth', 'guard_busy', 'timeout', 'base_broken', 'flaky') and previous and previous['kind'] == kind \
                    and not NETWORK_RE.search(detail or ''):
                normalized = normalize_failure_detail(detail)
                if normalized == normalize_failure_detail(previous['detail']):
                    self.block(task, block_question('harness_bug', 'Consecutive %s failures with normalized detail %s. '
                               'Fix the harness before running `resume --task %s`.'
                               % (kind, json.dumps(normalized), task['id'])))
                    return True
        return False

    def block(self, task, question, kind='blocked', detail='', announce=True):
        with self.tx(immediate=True):
            current = self.task(task['id'])
            if current and (current['state'] != task['state'] or current['state'] in ('done', 'superseded')):
                return
            if detail and self.add_failure(task, kind, detail, counted=False):
                return
            current = self.task(task['id']) or task
            escalation = current.get('escalation')
            fields = {}
            if escalation:
                fields['escalation'] = dict(escalation, outcome='blocked', outcome_at=now())
            if escalation:
                question = redact(self.escalated_question(current, escalation, question))
            else:
                question = clip(question, 4000)
            self.upd(task['id'], state='blocked', question=question, **fields)
            record = unblock.record_block(self, self.task(task['id']))
            if record['class'] == 'harness_bug':
                if not any(parse_supervisor_message(r[0])['event'] == 'harness_bug'
                           for r in self.db.execute('SELECT message FROM events WHERE task_id=?', (task['id'],))):
                    self.event(task['id'], question)
            elif announce and record['class'] != 'product_question':
                self.event(task['id'], supervisor_event('blocked', '%s' % question))

    @staticmethod
    def block_clock():
        return now()

    @staticmethod
    def block_message(question):
        return parse_supervisor_message(question)

    @staticmethod
    def normalize_block_failure(detail):
        return normalize_failure_detail(detail)

    @staticmethod
    def redact_block_data(text):
        return redact(text)

    @staticmethod
    def block_error_type():
        return SupervisorError

    def block_path_problem(self, path):
        return owned_path_problem(path, self.cfg.protected)

    @staticmethod
    def block_paths_overlap(first, second):
        return path_matches(first, second) or path_matches(second, first)

    @staticmethod
    def clean_block_review(review, sha):
        return (review.get('reviewed_sha') == sha and effective_review(review)[0] == 'approve'
                and not review_contradictions(review)[1])

    def queue_unblock(self, task):
        return unblock.queue(self, task)

    def block_peer(self, config):
        previous_path = os.environ.get('PATH', '')
        try:
            peer = Supervisor(config)
            peer.open_db()
            return peer
        finally:
            os.environ['PATH'] = previous_path

    def block_selfhost_definition(self, config, task, record):
        ops = load_sibling('ops')
        cfg = Config(config)
        evidence = {'project': self.cfg.project, 'config': str(self.cfg.path), 'task': task['id'],
                    'question': task.get('question'), 'failures': task.get('failures'),
                    'class': record['class'], 'signature': record['signature']}
        return ops.diagnosis_task(record['signature'], 'Unblock %s %s' % (self.cfg.project, task['id']),
                                  self.cfg.project, evidence, cfg.providers)

    def block_queue_peer(self, config, task):
        ops = load_sibling('ops')
        previous_path = os.environ.get('PATH', '')
        try:
            return ops.Live(dict(ops.DEFAULTS, selfhost=str(config)), unblock.home()).queue_diagnosis(task)
        except (ops.OpsError, ops.core.SupervisorError) as exc:
            raise SupervisorError(str(exc)) from exc
        finally:
            os.environ['PATH'] = previous_path

    def block_decision_safe(self, task, data):
        text = '\n'.join([self.worker_question(task) or task.get('question') or '', data['recommendation'],
                          data['evidence']] + data['options'])
        return (task['state'] == 'blocked' and not task['hold_reason']
                and (task['attempt'] or 0) < self.cfg.max_attempts
                and not SENSITIVE_QUESTION_RE.search(text)
                and not protected_mentions(text, self.cfg.protected)
                and not requested_owned_paths(text) and not requested_config(text)
                and not re.search(r'\bownership\b|\bowned paths?\b|\b(?:grant|extend|add|allow)\b[^\n]*\bconfig(?:uration)?\b', text, re.I))

    def block_environment_probe(self, task, record):
        active = record.get('probe')
        if active:
            cd = Path(active['check_dir'])
            if not active.get('pid') and now() - active['created_at'] < LAUNCH_GRACE_SECONDS:
                return None
            if self.check_alive(active, cd):
                return None
            report = read_json(cd / 'report.json')
            if report is None:
                cleanup = self.finish_preflight(cd)
                report = {'ok': False, 'cleanup': cleanup, 'evidence': ['runner ended without a report']}
                write_json(cd / 'report.json', report)
            if report.get('ok') is True and active['digest'] != self.cfg.digest:
                return False
            return report.get('ok') is True
        for other in self.tasks():
            probe = (unblock.get(self, other['id']) or {}).get('probe')
            if probe and self.check_alive(probe, Path(probe['check_dir'])):
                return None
        cd = self.new_preflight(self.cfg)
        active = {'check_dir': str(cd), 'digest': self.cfg.digest, 'created_at': now(), 'pid': None, 'proc_start': None}
        record['probe'] = active
        unblock.save(self, task['id'], record)
        env = child_env()
        env['PATH'] = self._service_path
        try:
            with open(cd / 'runner.log', 'ab') as log:
                process = subprocess.Popen([sys.executable, str(SCRIPT), '_preflight', '--check-dir', str(cd)],
                                           cwd=str(self.state_dir), env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            self.check_children[process.pid] = process
            active.update(pid=process.pid, proc_start=proc_start(process.pid))
            unblock.save(self, task['id'], record)
            self.event(task['id'], 'UNBLOCK: environment preflight started; report: %s' % (cd / 'report.json'))
        except OSError as exc:
            write_json(cd / 'report.json', {'ok': False, 'evidence': [redact(exc)]})
        return None

    def acquire_lock(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.state_dir / 'supervisor.lock'), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            other = os.read(fd, 64).decode(errors='replace').strip()
            os.close(fd)
            raise SupervisorError('another supervisor holds the lock (pid %s)' % (other or 'unknown'))
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self.lock_fd = fd

    def lock_holder(self):
        path = self.state_dir / 'supervisor.lock'
        if not path.exists():
            return None
        fd = os.open(str(path), os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return None
            except BlockingIOError:
                return os.read(fd, 64).decode(errors='replace').strip() or 'unknown'
        finally:
            os.close(fd)
