from __future__ import annotations

import argparse
import ast
import contextlib
import copy
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shlex
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

_journal_spec = importlib.util.spec_from_file_location('autopilot_journal', Path(__file__).resolve().with_name('journal.py'))
journal = importlib.util.module_from_spec(_journal_spec)
_journal_spec.loader.exec_module(journal)

SCRIPT = Path(__file__).resolve()
TMP_ALERT_ROOT = Path('/private/tmp')


def load_sibling(name):
    path = SCRIPT.parent / ('%s.py' % name)
    key = hashlib.sha1(str(path).encode()).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location('autopilot_%s_%s' % (name, key), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hostguard = load_sibling('hostguard')
capacity = load_sibling('capacity')
unblock = load_sibling('unblock')
TASK_STATES = ('queued', 'building', 'review_pending', 'reviewing', 'approved', 'integrating', 'done', 'blocked', 'superseded')
LIVE_JOB_STATES = ('launching', 'running', 'completing')
LAUNCH_GRACE_SECONDS = 30
ACTIVITY_SAMPLE_SECONDS = 60
CPU_ACTIVITY_SECONDS = 1.0
GUARD_BUSY_TEXT = 'retry later'
MAX_FIELD = 20000
RESTART_EXIT = 75
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
TASK_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
TASK_FIELDS = ('id', 'title', 'provider', 'depends_on', 'owned_paths', 'acceptance')
REJECTED_HOLD_PREFIX = 'Tasks file rejected this definition: '
TASKS_REJECTED_KEY = 'tasks_rejected'
MARKDOWN_HEADING_RE = re.compile(r'^(#{1,6})[ \t]+(.*)$')
TASK_TOKEN_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_-]*')
PRIORITY_LIMIT = 1000
SCORE_WEIGHTS = {'priority': 1000, 'playtest': 100, 'in_flight': 50, 'dependent': 10}
IN_FLIGHT_FIELDS = ('attempt', 'base_sha', 'candidate_sha', 'build_worktree', 'escalation')
FEEDBACK_CACHE_SECONDS = 60
CONFLICT_EVENT_RE = re.compile(r'^merge conflict with main (\w+) in (\d+) files: (\[.*\]); conflict-resolution build queued')
CONFLICT_MARKER_RE = re.compile(r'^(<<<<<<<|>>>>>>>) ', re.M)
SENSITIVE_QUESTION_RE = re.compile(
    r'billing|\bpaid\b|\bcredits?\b|overage|api[ _-]?keys?|api[ _-]?fallback|subscription|pricing|payment|\bcost|'
    r'product|direction|roadmap|vision|strateg|pivot|\bgenre|\bscope\b|\bgoals?\b|\bswitch|instead of|\breplac|\brewrit|'
    r'redesign|\bdisabl|bypass|circumvent|weaken|\brelax|loosen|\bskip|overrid|\bignor|suppress|turn(?:ing)? off|'
    r'unprotect|exempt|enforc|sandbox|safety|security|secret|credential|\btokens?\b|permission|sudo|--force|force[- ]push|'
    r'--no-verify|launch ?agent|launchctl|promot|AGENTS\.md|CLAUDE\.md', re.I)
SAFETY_CONFIG_KEYS = {'billing', 'api_fallback', 'providers', 'guard', 'checks', 'game_check', 'game_check_fast', 'docs_only_paths',
                      'protected_paths', 'private_data', 'tool_paths', 'network_review_paths', 'autonomy', 'repo',
                      'github_repo', 'base_branch', 'remote', 'state_dir', 'worktree_root', 'gh', 'git', 'npm',
                      'max_attempts', 'max_active_per_provider', 'max_check_jobs', 'owner', 'tasks_file', 'host_guard',
                      'allow_owned_overlap', 'ownership_mode', 'shared_paths', 'worker_secrets'}
MESSAGE_EVENT_PREFIXES = {'blocked': 'BLOCKED:', 'done': 'DONE:', 'playtest': 'PLAYTEST:', 'health': 'HEALTH:',
                          'harness_bug': 'HARNESS BUG:', 'auto_answered': 'worker question auto-answered',
                          'operator_block': 'operator block', 'digest': 'DIGEST:', 'direction': 'DIRECTION:'}
LEASE_STATES = ('review_pending', 'reviewing', 'approved', 'integrating')
INTERVENTION_CAUSES = ('worker_question', 'ownership', 'harness_bug', 'environment', 'flaky', 'conflict', 'criterion', 'other')
ENVIRONMENT_FAILURES = ('environment', 'auth', 'guard_busy', 'guard_run', 'not_launched', 'rate_limit', 'pinned_port')
FLAKY_FAILURES = ('timeout', 'check_lost', 'lost_job', 'stale_merge_checks')
CONFLICT_FAILURES = ('unresolved_conflict', 'integration')
OPERATOR_COMMANDS = ('answer', 'resume', 'pause', 'block', 'hold', 'release', 'supersede', 'withdraw-finding',
                     'amend', 'restore-attempt', 'note')
ATTEMPT_COLUMNS = {'build': 'attempt', 'review': 'review_attempt', 'integration': 'integration_attempt'}
HUMAN_ONLY_PATTERNS = (
    ("the operator's machine", re.compile(
        r"\b(?:operator|owner)['’]s (?:Mac|MacBook|machine|computer|laptop|iPhone|iPad|phone|device|hardware)\b"
        r"|\b(?:real|physical|actual|target) (?:device|hardware|iPhone|iPad|phone|Mac)s?\b", re.I)),
    ('frame rate', re.compile(r'\b\d+\s?fps\b|\bframe[- ]?rates?\b|\bframes per second\b|\bdropped frames\b', re.I)),
    ('latency on real hardware', re.compile(r'\binput[- ]to[- ]paint\b|\b(?:input|touch|tap|click) latency\b', re.I)),
    ('subjective feel', re.compile(
        r'\b(?:feels?|feeling) (?:fun|good|great|smooth|snappy|responsive|polished|right|natural|fast|satisfying)\b'
        r'|\bfun to (?:play|use)\b|\bis fun\b|\bsatisfying\b|\bdelightful\b|\bgame ?feel\b'
        r'|\blooks? (?:great|good|polished|beautiful)\b', re.I)),
    ("the operator's judgment", re.compile(
        r"\b(?:fun|enjoy(?:able|ment)?|engaging|believab(?:le|ility)|immersive|exciting|boring|tedious|compelling|feels?|feeling)\b"
        r"|\b(?:operator|owner)['’]s (?:taste|judgment|judgement|expectations?|preferences?|opinion|playtest)\b"
        r"|\bthe operator (?:wants|expects|would (?:care|want|enjoy))\b"
        r"|\bwhether .{0,80}\bthe operator\b", re.I)),
    ('real accounts or network', re.compile(
        r'\breal (?:accounts?|users?|payments?|network|credentials)\b|\bproduction (?:accounts?|credentials)\b'
        r'|\blive (?:network|accounts?|services?)\b|\bApp Store\b|\bTestFlight\b', re.I)),
)
HEADLESS_PROXY_RE = re.compile(
    r'\bheadless\b|\bPerformanceObserver\b|\blong ?tasks?\b|\bnpm (?:run|test)\b|\bpytest\b|\bunittest\b'
    r'|\b(?:unit|automated|regression|focused|integration|browser|e2e) tests?\b'
    r'|\btests? (?:assert|cover|prove|verif|check|pass)|\bfixtures?\b|\bsnapshots?\b|\bexit (?:code|status)\b'
    r'|\bassert(?:s|ions?)?\b|\bbenchmarks?\b|\bmeasured (?:by|with|in)\b|\brecorder\b|\bscripts?\b'
    r'|\bcommands?\b|\bCLI\b|\bplaywright\b|\bpuppeteer\b|\blighthouse\b', re.I)
HUMAN_BASES = ('perception', 'hardware', 'account', 'network')


ENV_ALLOW = {
    'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'TMPDIR', 'TMP', 'TEMP', 'npm_config_cache', 'LANG', 'TERM', 'TZ',
    'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME',
    'XDG_DATA_HOME', 'XDG_STATE_HOME', '__CF_USER_TEXT_ENCODING',
}
ENV_ALLOW_PREFIX = ('LC_',)

SECRET_NAME_RE = re.compile(r'(API_?KEY|AUTH_?TOKEN|ACCESS_?TOKEN|SECRET|PASSWORD|CREDENTIAL|_TOKEN$|BASE_URL|API_BASE)', re.I)
PROVIDER_PREFIX_RE = re.compile(r'^(ANTHROPIC_|OPENAI_|CLAUDE|CODEX_|AWS_BEARER_TOKEN_BEDROCK|AZURE_OPENAI|VERTEX_|GOOGLE_VERTEX)', re.I)

NETWORK_RE = unblock.NETWORK_RE
RATE_RE = re.compile(r'rate.?limit|usage limit|too many requests|\b429\b|\b529\b|quota|limit reached|hit your (usage )?limit|out of (credits|usage)|at capacity|overloaded', re.I)
AUTH_RE = re.compile(r'not logged in|unauthori[sz]ed|\b401\b|authentication (failed|error|required)|invalid (api key|token|credentials)|please (run )?/?log ?in|login required|token (has )?expired', re.I)
REDACT_RE = re.compile(r'(sk-[A-Za-z0-9_-]{8,}|gh[opsur]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|xox[abprs]-[A-Za-z0-9-]{8,}|Bearer\s+[A-Za-z0-9._~+/-]{8,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})')
WORKER_SECRET_VALUES = set()
OPERATOR_NAMES = set()

CHECK_ITEM = {
    'type': 'object', 'additionalProperties': False, 'required': ['command', 'result', 'details'],
    'properties': {
        'command': {'type': 'string'},
        'result': {'type': 'string', 'enum': ['pass', 'fail', 'not_run']},
        'details': {'type': 'string'},
    },
}
FINDING_ACTIONS = ('fixed', 'disputed', 'cannot_in_environment')
BUILD_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['status', 'summary', 'checks', 'limitations', 'question', 'lessons', 'finding_responses'],
    'properties': {
        'status': {'type': 'string', 'enum': ['complete', 'blocked']},
        'summary': {'type': 'string'},
        'checks': {'type': 'array', 'items': CHECK_ITEM},
        'limitations': {'type': 'array', 'items': {'type': 'string'}},
        'question': {'type': 'string'},
        'lessons': {'type': 'array', 'items': {'type': 'string'}},
        'finding_responses': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'action', 'evidence'],
            'properties': {'id': {'type': 'string'},
                           'action': {'type': 'string', 'enum': list(FINDING_ACTIONS)},
                           'evidence': {'type': 'string'}}}},
    },
}
SCOPE_EXTENSION_ITEM = {
    'type': 'object', 'additionalProperties': False, 'required': ['path', 'reason'],
    'properties': {'path': {'type': 'string'}, 'reason': {'type': 'string'}},
}
DECLARED_BUILD_SCHEMA = dict(BUILD_SCHEMA, required=BUILD_SCHEMA['required'] + ['scope_extensions'],
                             properties=dict(BUILD_SCHEMA['properties'],
                                             scope_extensions={'type': 'array', 'items': SCOPE_EXTENSION_ITEM}))
REVIEW_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['verdict', 'reviewed_sha', 'summary', 'findings', 'prior_findings', 'dispute_rulings',
                 'human_verification', 'checks', 'lessons'],
    'properties': {
        'verdict': {'type': 'string', 'enum': ['approve', 'revise']},
        'reviewed_sha': {'type': 'string'},
        'summary': {'type': 'string'},
        'findings': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['severity', 'file', 'detail', 'criterion', 'regression'],
            'properties': {
                'severity': {'type': 'string', 'enum': ['blocking', 'major', 'minor']},
                'file': {'type': 'string'},
                'detail': {'type': 'string'},
                'criterion': {'type': 'string'},
                'regression': {'type': 'object', 'additionalProperties': False,
                               'required': ['steps', 'before', 'after'],
                               'properties': {k: {'type': 'string'} for k in ('steps', 'before', 'after')}},
            }}},
        'prior_findings': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'status', 'evidence'],
            'properties': {'id': {'type': 'string'},
                           'status': {'type': 'string', 'enum': ['resolved', 'unresolved']},
                           'evidence': {'type': 'string'}}}},
        'dispute_rulings': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'ruling', 'reason'],
            'properties': {'id': {'type': 'string'},
                           'ruling': {'type': 'string', 'enum': ['upheld', 'withdrawn']},
                           'reason': {'type': 'string'}}}},
        'human_verification': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['criterion', 'item', 'basis', 'reason'],
            'properties': {'criterion': {'type': 'string'}, 'item': {'type': 'string'},
                           'basis': {'type': 'string', 'enum': list(HUMAN_BASES)},
                           'reason': {'type': 'string'}}}},
        'checks': {'type': 'array', 'items': CHECK_ITEM},
        'lessons': {'type': 'array', 'items': {'type': 'string'}},
    },
}


UNRECORDED_REVIEW_SCHEMA = dict(
    REVIEW_SCHEMA, required=[k for k in REVIEW_SCHEMA['required'] if k != 'human_verification'],
    properties={k: v for k, v in REVIEW_SCHEMA['properties'].items() if k != 'human_verification'})


class SupervisorError(Exception):
    pass


class GuardBusy(SupervisorError):
    pass


class CapacityDeferred(SupervisorError):
    pass


class SchemaError(ValueError):
    pass




def now() -> float:
    return time.time()


def duration_text(seconds) -> str:
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return '%dh%02dm' % (seconds // 3600, seconds % 3600 // 60)
    return '%dm%02ds' % (seconds // 60, seconds % 60)


def iso(ts) -> str:
    if not ts:
        return '-'
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))


def redact(text) -> str:
    if text is None:
        return ''
    text = str(text)
    for value in sorted(WORKER_SECRET_VALUES, key=len, reverse=True):
        text = text.replace(value, '[REDACTED]')
    for name, value in os.environ.items():
        if value and len(value) >= 8 and (SECRET_NAME_RE.search(name) or PROVIDER_PREFIX_RE.match(name) and 'TOKEN' in name.upper()):
            text = text.replace(value, '[REDACTED]')
    return REDACT_RE.sub('[REDACTED]', text)


def remember_secret(value):
    variants = {value}
    for _ in range(3):
        variants.update(json.dumps(v, ensure_ascii=ascii_only)[1:-1]
                        for v in tuple(variants) for ascii_only in (False, True))
    WORKER_SECRET_VALUES.update(variants)


def worker_secret(name, entry, roots):
    path = Path(entry['file'])
    try:
        target = path.resolve()
        for location in (path, target):
            if any(location == Path(root) or Path(root) in location.parents for root in roots):
                return 'missing', None
            if any(os.path.lexists(parent / '.git') or parent.name == '.git'
                   or ((parent / 'HEAD').is_file() and (parent / 'objects').is_dir() and (parent / 'refs').is_dir())
                   for parent in location.parents):
                return 'missing', None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return 'missing', None
            if stat.S_IMODE(info.st_mode) != 0o600:
                return 'wrong-mode', None
            contents = source.read(65537)
            after = os.fstat(source.fileno())
        if (len(contents) > 65536 or path.resolve() != target or path.stat() != after
                or (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            return 'missing', None
        matches = [line.partition('=')[2] for line in contents.decode('utf-8').splitlines()
                   if line.startswith(name + '=')]
        if len(matches) != 1 or not matches[0] or '\0' in matches[0]:
            return 'missing', None
        remember_secret(matches[0])
        return 'present', matches[0]
    except (OSError, ValueError, UnicodeError):
        return 'missing', None


def worker_secret_env(entries, roots, task=None, kind=None):
    env = {}
    for name, entry in entries.items():
        status, value = worker_secret(name, entry, roots)
        matching = task and kind in entry['jobs'] and any(
            task['id'] == scope or any(path == scope or path.startswith(scope.rstrip('/') + '/') for path in task['owned_paths'])
            for scope in entry['for'])
        if matching:
            if status != 'present':
                raise SupervisorError('worker secret %s: %s' % (name, status))
            env[name] = value
    return env


@contextlib.contextmanager
def captured_output(path, mode='wb'):
    reader, writer = os.pipe()
    errors = []
    finished = threading.Event()

    def copy():
        try:
            values = set(WORKER_SECRET_VALUES)
            values.update(value for name, value in os.environ.items() if value and len(value) >= 8
                          and (SECRET_NAME_RE.search(name) or PROVIDER_PREFIX_RE.match(name) and 'TOKEN' in name.upper()))
            patterns = sorted((v.encode() for v in values), key=len, reverse=True)
            keep = max([4096] + [len(v) for v in patterns])
            pending = b''
            with os.fdopen(reader, 'rb', buffering=0) as source, open(path, mode) as destination:
                while True:
                    ready, _, _ = select.select([source], [], [], 0.1)
                    if not ready and not finished.is_set():
                        continue
                    chunk = source.read(65536) if ready else b''
                    pending += chunk
                    cut = max(0, len(pending) - keep) if chunk else len(pending)
                    if chunk:
                        previous = None
                        while previous != cut:
                            previous = cut
                            for value in patterns:
                                start = pending.rfind(value, 0, min(len(pending), cut + len(value)))
                                if 0 <= start < cut < start + len(value):
                                    cut = start
                        while cut and cut < len(pending) and pending[cut] & 0xc0 == 0x80:
                            cut -= 1
                    if cut:
                        destination.write(redact(pending[:cut].decode('utf-8', errors='replace')).encode())
                        destination.flush()
                        pending = pending[cut:]
                    if not chunk:
                        break
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=copy, daemon=True)
    thread.start()
    try:
        with os.fdopen(writer, 'wb', buffering=0) as output:
            yield output
    finally:
        finished.set()
        thread.join()
    if errors:
        raise SupervisorError('captured output could not be redacted')


def clip(text, limit=MAX_FIELD) -> str:
    text = redact(text)
    if len(text) <= limit:
        return text
    return text[: limit // 2] + '\n...[truncated]...\n' + text[-limit // 2:]


def failed_test_names(text):
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    names = re.findall(r'^(?:FAIL|ERROR): (.+)$', text, re.M)
    names += re.findall(r'^\s*(?:not ok \d+\s*-\s*|[✖×]\s+)(.+?)(?:\s+\([\d.]+m?s\))?$', text, re.M)
    return sorted({name for name in names if name != 'failing tests:'})


def check_records(db, prefix, at=None):
    entries = [json.loads(r[0]) for r in db.execute(
        'SELECT value FROM settings WHERE key GLOB ? ORDER BY key', (prefix + '*',))]
    if prefix == 'flaky:':
        cutoff = (now() if at is None else at) - 86400
        for entry in entries:
            entry['recent'] = [stamp for stamp in entry['recent'] if stamp >= cutoff]
    return entries


def normalize_failure_detail(detail):
    text = redact(detail)
    text = re.sub(r'''(["'])(?:[A-Za-z]:[\\/]|~?/|\.{1,2}/)[^"'\n]*\1''', '<path>', text)
    text = re.sub(r'''(?<!\w)(?:[A-Za-z]:[\\/]|~?[\\/]|\.{1,2}[\\/]|[\w.-]+[\\/])[^\s"'<>|,;)\]}]+''', '<path>', text)
    text = re.sub(r'\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}| UTC)?', '<time>', text)
    text = re.sub(r'\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b[\w.-]+-(?:build|review)-\d+\b', '<job>', text, flags=re.I)
    text = re.sub(r'\b[0-9a-f]{7,40}\b', lambda m: '<number>' if m[0].isdigit() else '<sha>', text, flags=re.I)
    text = re.sub(r'\d+(?:\.\d+)?', '<number>', text)
    return ' '.join(text.split())


def check_failure_signature(command, failed):
    names = failed.get('failed_tests') or failed_test_names(failed.get('tail', ''))
    if names:
        key = sorted(set(names))
    else:
        tail = failed.get('tail', '')
        key = normalize_failure_detail(tail.split('\n', 1)[1] if '\n' in tail.strip('\n') else tail)
    return hashlib.sha256(json.dumps([command, key], sort_keys=True).encode()).hexdigest()[:20]


def write_json(path: Path, data) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp%d' % os.getpid())
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


def read_json(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def read_text(path: Path, limit=None) -> str:
    try:
        data = Path(path).read_text(errors='replace')
    except OSError:
        return ''
    return data if limit is None else data[-limit:]


def playtest_gate_ids(text, ids):
    known = {i for i in ids if isinstance(i, str)}
    found, level, fenced = set(), None, False
    for line in (text or '').splitlines():
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            continue
        if fenced:
            continue
        heading = MARKDOWN_HEADING_RE.match(line)
        if heading:
            depth = len(heading.group(1))
            if level is not None and depth <= level:
                level = None
            if level is None and 'playtest' in heading.group(2).lower():
                level = depth
        if level is None:
            continue
        for token in TASK_TOKEN_RE.findall(line):
            found.add(token.rstrip('-'))
            found.update(token.split('-'))
    return found & known


def playtest_message(build, destination):
    command = shlex.join(['python3', '-m', 'http.server', '8000', '--bind', '127.0.0.1',
                          '--directory', str(Path(destination) / 'web')])
    message = supervisor_event('playtest', 'build %s. Run: %s ; open http://127.0.0.1:8000/.' % (build['candidate_sha'], command))
    if build.get('playtest_instructions'):
        message += ' Instructions at this SHA: %s.' % ', '.join(build['playtest_instructions'])
    human = build.get('human_verification') or []
    if human:
        message += ' Human verification (%d): %s.' % (len(human), '; '.join(
            clip(human_check_label(item.get('task'), item), 300) for item in human[:10]))
        if len(human) > 10:
            message += ' +%d more in PLAYTEST.md.' % (len(human) - 10)
    return message + ' Record feedback with the build SHA in %s on main.' % build.get('feedback_file', 'docs/FEEDBACK.md')


def run_cmd(args, cwd=None, env=None, timeout=600, stdin_text=None, new_session=False):

    try:
        p = subprocess.run([str(a) for a in args], cwd=cwd, env=env, input=stdin_text,
                           stdin=None if stdin_text is not None else subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout,
                           start_new_session=new_session)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError as e:
        return 127, '', str(e)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors='replace') if isinstance(e.stdout, bytes) else (e.stdout or '')
        return 124, out, 'timed out after %ss' % timeout


def child_env(base=None) -> dict:

    base = os.environ if base is None else base
    env = {}
    for k, v in base.items():
        if k not in ENV_ALLOW and not k.startswith(ENV_ALLOW_PREFIX):
            continue
        if SECRET_NAME_RE.search(k) or (PROVIDER_PREFIX_RE.match(k) and k not in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR')):
            continue
        env[k] = v
    env.setdefault('PATH', '/usr/bin:/bin:/usr/sbin:/sbin')
    return env


def prepend_path(dirs) -> None:
    current = [p for p in os.environ.get('PATH', '').split(os.pathsep) if p]
    os.environ['PATH'] = os.pathsep.join([d for d in dirs if d not in current] + current)


def tool_env() -> dict:

    env = {k: v for k, v in os.environ.items()
           if not (PROVIDER_PREFIX_RE.match(k) and k not in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR'))}
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GH_PROMPT_DISABLED'] = '1'
    return env


def proc_info(pid):
    rc, out, _ = run_cmd(['ps', '-o', 'stat=', '-o', 'lstart=', '-p', str(pid)], timeout=15)
    out = out.strip()
    if rc != 0 or not out:
        return None
    parts = out.split(None, 1)
    return parts[0], (parts[1].strip() if len(parts) > 1 else '')


def proc_start(pid):
    info = proc_info(pid)
    return info[1] if info else None


def proc_alive(pid, start) -> bool:
    if not pid:
        return False
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return False
    except (ChildProcessError, OSError):
        pass
    info = proc_info(pid)
    if not info or info[0].startswith('Z'):
        return False
    return not start or info[1] == start


def lstart_seconds(text):
    try:
        return time.mktime(time.strptime(' '.join((text or '').split()), '%a %b %d %H:%M:%S %Y'))
    except (ValueError, OverflowError):
        return None


def group_state(pgid, start=None):
    if not pgid:
        return False
    rc, out, _ = run_cmd(['ps', '-Ao', 'pid=,pgid=,stat=,lstart='], timeout=15)
    if rc != 0 or not out.strip():
        return None
    floor = lstart_seconds(start) if start else None
    members = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3 or not parts[0].isdigit() or parts[1] != str(pgid) or parts[2].startswith('Z'):
            continue
        began = ' '.join(parts[3].split()) if len(parts) > 3 else ''
        if int(parts[0]) == int(pgid) and start and began != ' '.join(start.split()):
            return False
        members.append(lstart_seconds(began))
    if members and (floor is None or any(seconds is None for seconds in members)):
        return None
    return any(seconds >= floor for seconds in members)


def group_alive(pgid, start=None) -> bool:
    return group_state(pgid, start) is not False


def processes_matching(token: str):

    rc, out, _ = run_cmd(['ps', '-ww', '-Ao', 'pid=,command='], timeout=15)
    pattern = re.compile(re.escape(token) + r'(?=$|[\s/])')
    found = []
    for line in out.splitlines():
        line = line.strip()
        if pattern.search(line):
            pid = int(line.split(None, 1)[0])
            if pid != os.getpid():
                found.append(pid)
    return found


def cpu_seconds(text):
    days, _, clock = text.strip().rpartition('-')
    try:
        total = 0.0
        for part in clock.split(':'):
            total = total * 60 + float(part)
        return total + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def process_table():
    rc, out, _ = run_cmd(['ps', '-Ao', 'pid=,ppid=,pgid=,time='], timeout=15)
    if rc != 0 or not out.strip():
        return None
    table = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 4 or not all(p.isdigit() for p in parts[:3]):
            continue
        seconds = cpu_seconds(parts[3])
        if seconds is not None:
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), seconds)
    return table


def group_cpu_seconds(table, pgid, roots):
    children = {}
    for pid, (parent, _, _) in table.items():
        children.setdefault(parent, []).append(pid)
    members = {pid for pid, (_, group, _) in table.items() if pgid and group == pgid}
    seen = set()
    frontier = [pid for pid in roots if pid in table]
    while frontier:
        pid = frontier.pop()
        if pid not in seen:
            seen.add(pid)
            frontier.extend(children.get(pid, ()))
    return sum(table[pid][2] for pid in members | seen)


def claude_projects_dir(raw):
    claude_home = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
    return Path(raw.get('claude_projects_dir') or claude_home / 'projects').expanduser()


def activity_sources(job, claude_projects):
    sources = []
    if job['provider'] == 'claude' and job['worktree']:
        newest = [f for f in (newest_file(d, '.jsonl') for d in claude_project_dirs(claude_projects, job['worktree'])) if f]
        if newest:
            mtime, size, name = max(newest)
            sources.append((mtime, 'claude transcript %s %d bytes' % (name, size)))
    if job['job_dir']:
        try:
            st = (Path(job['job_dir']) / 'stdout.log').stat()
            sources.append((st.st_mtime, 'stdout %d bytes' % st.st_size))
        except OSError:
            pass
    if job.get('activity_cpu') is not None:
        sources.append((job.get('activity_at') or 0, 'process cpu %.1fs' % job['activity_cpu']))
    return sources


def job_activity(job, claude_projects, t=None):
    t = now() if t is None else t
    start = job['started_at'] or job['created_at'] or t
    sources = activity_sources(job, claude_projects)
    last = max([start] + [at for at, _ in sources])
    evidence = ['%s, %s' % (label, '%s ago' % duration_text(t - at) if at else 'no growth observed')
                for at, label in sources] or ['no transcript, stdout or process sample yet']
    return {'at': last, 'age_seconds': int(max(0, t - last)), 'evidence': '; '.join(evidence)}


def claude_project_dirs(projects, worktree):
    names = {re.sub(r'[^A-Za-z0-9]', '-', path) for path in (worktree, os.path.realpath(worktree))}
    found = [projects / name for name in names if len(name) <= 200 and (projects / name).is_dir()]
    long_names = [name for name in names if len(name) > 200]
    if long_names:
        try:
            found += [Path(e.path) for e in os.scandir(projects) if e.is_dir()
                      and any(e.name.startswith(name[:200] + '-') for name in long_names)]
        except OSError:
            pass
    return found


def newest_file(directory, suffix):
    best = None
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return None
    for entry in entries:
        if not entry.name.endswith(suffix):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if entry.is_file() and (best is None or st.st_mtime > best[0]):
            best = (st.st_mtime, st.st_size, entry.name)
    return best


def json_documents(text):

    docs, dec, i, n = [], json.JSONDecoder(), 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        try:
            obj, i = dec.raw_decode(text, i)
        except ValueError:
            nl = text.find('\n', i)
            if nl < 0:
                break
            i = nl + 1
            continue
        docs.append(obj)
    return docs


def claude_result_event(text):





    events = []
    for doc in json_documents(text):
        if isinstance(doc, list):
            events.extend(e for e in doc if isinstance(e, dict))
        elif isinstance(doc, dict):
            events.append(doc)
    results = [e for e in events if e.get('type') == 'result']
    return results[-1] if results else None


def review_contradictions(res):

    serious = [f for f in res.get('findings') or [] if f.get('severity') in ('blocking', 'major')]
    failed = [c for c in res.get('checks') or [] if c.get('result') == 'fail']
    return serious, failed


def effective_review(res):
    verdict = res.get('verdict')
    findings = list(res.get('findings') or [])
    if verdict == 'approve':
        serious, _ = review_contradictions(res)
        if serious:
            return 'revise', findings + [{'severity': 'major', 'file': '', 'detail':
                                          'Reviewer returned approve with blocking/major findings; treated as revise.'}]
        return 'approve', findings
    return verdict, findings or [{'severity': 'major', 'file': '', 'detail': res.get('summary')}]


def validate_schema(value, schema, where='$'):
    t = schema.get('type')
    if t == 'object':
        if not isinstance(value, dict):
            raise SchemaError('%s: expected object' % where)
        props = schema.get('properties', {})
        for key in schema.get('required', []):
            if key not in value:
                raise SchemaError('%s: missing %s' % (where, key))
        if schema.get('additionalProperties') is False:
            extra = set(value) - set(props)
            if extra:
                raise SchemaError('%s: unexpected %s' % (where, sorted(extra)))
        for key, sub in props.items():
            if key in value:
                validate_schema(value[key], sub, where + '.' + key)
    elif t == 'array':
        if not isinstance(value, list):
            raise SchemaError('%s: expected array' % where)
        if len(value) > 500:
            raise SchemaError('%s: too many items' % where)
        for i, item in enumerate(value):
            validate_schema(item, schema.get('items', {}), '%s[%d]' % (where, i))
    elif t == 'string':
        if not isinstance(value, str):
            raise SchemaError('%s: expected string' % where)
        if 'enum' in schema and value not in schema['enum']:
            raise SchemaError('%s: %r not in %s' % (where, value[:40], schema['enum']))
        if len(value) > 100000:
            raise SchemaError('%s: string too long' % where)
    return value


def repair_limit(count):
    return max(200, 20 * count)


def file_list_json(files, limit=2500):
    shown = []
    for f in files:
        if len(json.dumps(shown + [f])) > limit:
            break
        shown.append(f)
    return json.dumps(shown)


def path_matches(path: str, pattern: str) -> bool:
    if pattern.endswith('/'):
        return path.startswith(pattern)
    return path == pattern


def ownership_transferred(task, by_id):
    replacements = [by_id.get(tid) for tid in task.get('superseded_by') or []]
    return task['state'] == 'superseded' and bool(task.get('candidate_sha')) and bool(replacements) and all(
        replacement and (replacement.get('candidate_dependency') or {}).get('task') == task['id']
        and (replacement.get('candidate_dependency') or {}).get('sha') == task['candidate_sha']
        for replacement in replacements)


def dependency_warnings(tasks):
    by_id = {t['id']: t for t in tasks}
    warnings = []

    def roles(task):
        parts = {part.lower() for path in task['owned_paths'] for part in Path(path).parts}
        return (bool(parts & {'ui', 'web', 'frontend', 'client', 'views', 'components', 'screens'}),
                bool(parts & {'engine', 'backend', 'server', 'simulation', 'sim', 'core'}))

    for task in tasks:
        for tid in task['depends_on']:
            dependency = by_id.get(tid)
            if dependency is None:
                continue
            overlap = sorted({a for a in task['owned_paths'] for b in dependency['owned_paths']
                              if path_matches(a, b) or path_matches(b, a)})
            text = '\n'.join([task['title'], *task['acceptance']])
            explicit = re.search(r'(?<![\w-])%s(?![\w-])' % re.escape(tid), text) or any(
                path.rstrip('/') in text for path in dependency['owned_paths']
                if not any(path_matches(path, owned) or path_matches(owned, path) for owned in task['owned_paths']))
            if overlap and not explicit:
                warnings.append((task['id'], 'DEPENDENCY LINT: %s -> %s may serialize only overlapping owned paths %s; '
                                 'H012 handles file conflicts. Keep this edge only for a behavioral prerequisite.'
                                 % (task['id'], tid, ', '.join(overlap))))
            other_dependencies = [by_id.get(d) for d in task['depends_on'] if d != tid]
            if (roles(dependency) == (True, True) and roles(task) == (True, False)
                    and all(d and d.get('state') == 'done' for d in other_dependencies)):
                warnings.append((dependency['id'], 'DEPENDENCY LINT: %s mixes UI and engine paths while %s waits only '
                                 'on this mixed task and owns UI paths; consider splitting UI and engine work.'
                                 % (tid, task['id'])))
    return warnings


def parse_tasks_file(data):
    tasks = json.loads(data)
    if not isinstance(tasks, list):
        raise SupervisorError('tasks file must be a list')
    return tasks


def strings(value, nonempty=False):
    return isinstance(value, list) and (bool(value) or not nonempty) and all(
        isinstance(item, str) and (item.strip() or not nonempty) for item in value)


def dependency_cycles(graph):
    on_cycle = {}
    for start in graph:
        stack, seen = [(start, [start])], set()
        while stack and start not in on_cycle:
            node, path = stack.pop()
            for nxt in graph.get(node, ()):
                if nxt == start:
                    on_cycle[start] = path + [start]
                    break
                if nxt in graph and nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, path + [nxt]))
    return on_cycle


def task_definition_problems(tasks, providers, protected):
    labels, problems = [], {}

    def reject(label, reason):
        if reason not in problems.setdefault(label, []):
            problems[label].append(reason)
    counts = {}
    for t in tasks:
        if isinstance(t, dict) and isinstance(t.get('id'), str):
            counts[t['id']] = counts.get(t['id'], 0) + 1
    for i, t in enumerate(tasks):
        tid = t.get('id') if isinstance(t, dict) else None
        label = tid if isinstance(tid, str) and TASK_ID_RE.fullmatch(tid) else 'tasks[%d]' % i
        labels.append(label)
        if not isinstance(t, dict):
            reject(label, 'entry is not an object')
            continue
        if label != tid:
            reject(label, 'missing id' if tid is None else 'id %r must match %s' % (clip(str(tid), 120), TASK_ID_RE.pattern))
        elif counts[tid] > 1:
            reject(label, 'duplicate task id')
        missing = [key for key in TASK_FIELDS if key not in t]
        if missing:
            reject(label, 'missing %s' % ', '.join(missing))
        if 'title' in t and not (isinstance(t['title'], str) and t['title'].strip()):
            reject(label, 'title must be a nonempty string')
        if 'provider' in t and (not isinstance(t['provider'], str) or t['provider'] not in providers):
            reject(label, 'unknown provider %s' % clip(str(t['provider']), 120))
        if 'acceptance' in t and not strings(t['acceptance'], nonempty=True):
            reject(label, 'acceptance must be a nonempty list of nonempty strings')
        if 'priority' in t and (type(t['priority']) is not int or abs(t['priority']) > PRIORITY_LIMIT):
            reject(label, 'priority must be an integer from -%d to %d' % (PRIORITY_LIMIT, PRIORITY_LIMIT))
        if 'depends_on' in t:
            if not strings(t['depends_on']):
                reject(label, 'depends_on must be a list of task ids')
            else:
                for d in t['depends_on']:
                    if d not in counts:
                        reject(label, 'depends on unknown %s' % clip(d, 120))
        if 'owned_paths' in t:
            if not strings(t['owned_paths'], nonempty=True):
                reject(label, 'owned_paths must be a nonempty list of paths')
            else:
                for p in t['owned_paths']:
                    unsafe = owned_path_problem(p, ())
                    if unsafe:
                        reject(label, unsafe)
                    elif any(path_matches(p, pat) or path_matches(pat, p) for pat in protected):
                        reject(label, 'owns protected path %s (infrastructure tasks are not supported)' % p)
    graph = {t['id']: list(t['depends_on']) for i, t in enumerate(tasks)
             if isinstance(t, dict) and labels[i] == t.get('id') and strings(t.get('depends_on'))}
    for tid, path in dependency_cycles(graph).items():
        reject(tid, 'dependency cycle %s' % ' -> '.join(path))
    return labels, {label: '; '.join(reasons) for label, reasons in problems.items()}


def rejection_held(task):
    return (task['state'] == 'blocked' and (task.get('hold_reason') or '').startswith(REJECTED_HOLD_PREFIX)
            and not task.get('attempt') and not task.get('base_sha'))


def task_unstarted(task, preference):
    if rejection_held(task):
        return True
    return (task['state'] == 'queued' and not task['attempt'] and not task['base_sha'] and not task.get('escalation')
            and not preference and not any(str(a).startswith(('Operator answer', 'Operator amendment'))
                                           for a in task['acceptance'] or []))


def ignored_definition_change(task, definition, preference):
    origin = preference or (task.get('escalation') or {}).get('from')
    if origin:
        task = dict(task, provider=origin)
    return [k for k in ('provider', 'depends_on', 'owned_paths', 'acceptance') if task[k] != definition[k]]


def review_tasks_file(tasks, providers, protected, existing, preferences):
    labels, rejected = task_definition_problems(tasks, providers, protected)
    valid = [(i, t) for i, t in enumerate(tasks) if labels[i] not in rejected]
    ignored = []
    for _, t in valid:
        row = existing.get(t['id'])
        if row is not None and not task_unstarted(row, preferences.get(t['id'])):
            changed = ignored_definition_change(row, t, preferences.get(t['id']))
            if changed:
                ignored.append((t['id'], 'definition change ignored for started task: %s' % changed))
    return {'labels': labels, 'valid': valid, 'rejected': rejected, 'ignored': ignored,
            'lint': dependency_warnings([t for _, t in valid])}


def read_task_rows(dbfile, mode):
    db = sqlite3.connect('file:%s?mode=%s' % (dbfile.as_posix().replace('?', '%3f').replace('#', '%23'), mode),
                         uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN')
        existing = {r['id']: Supervisor._decode(r) for r in db.execute('SELECT * FROM tasks')}
        settings = dict(db.execute("SELECT key, value FROM settings WHERE key LIKE 'provider_preference:%' "
                                   "OR key=?", (TASKS_REJECTED_KEY,)).fetchall())
    finally:
        db.close()
    preferences = {key.split(':', 1)[1]: value for key, value in settings.items() if key.startswith('provider_preference:')}
    try:
        rejections = json.loads(settings.get(TASKS_REJECTED_KEY) or '{}')
    except ValueError:
        rejections = {}
    return existing, preferences, rejections if isinstance(rejections, dict) else {}


def file_stamps(files):
    stamps = []
    for f in files:
        try:
            st = f.stat()
        except FileNotFoundError:
            stamps.append(None)
        else:
            stamps.append((st.st_size, st.st_mtime_ns, st.st_ino))
    return stamps


def read_task_state(state_dir):
    path = Path(state_dir) / 'autopilot.sqlite3'
    if not path.is_file():
        return None
    files = [path, Path(str(path) + '-wal')]
    with tempfile.TemporaryDirectory(prefix='autopilot-validate-') as copy:
        for _ in range(50):
            before = file_stamps(files)
            try:
                for f, stamp in zip(files, before):
                    target = Path(copy) / f.name
                    if stamp is not None:
                        shutil.copyfile(f, target)
                    elif target.exists():
                        target.unlink()
            except FileNotFoundError:
                continue
            if file_stamps(files) == before:
                return read_task_rows(Path(copy) / path.name, 'rw')
            time.sleep(0.1)
    raise sqlite3.OperationalError('state database kept changing while it was copied; retry')


def validate_tasks_command(cfg, path=None, out=print):
    path = Path(path).resolve() if path else cfg.tasks_file
    try:
        tasks = parse_tasks_file(path.read_bytes())
    except (OSError, ValueError, SupervisorError) as e:
        out('ERROR tasks file %s: %s' % (path, e))
        return 1
    try:
        state = read_task_state(cfg.state_dir)
    except sqlite3.Error as e:
        out('ERROR state database %s unreadable: %s' % (cfg.state_dir, e))
        return 1
    existing, preferences, rejections = state or ({}, {}, {})
    review = review_tasks_file(tasks, cfg.providers, cfg.protected, existing, preferences)
    for label, reason in review['rejected'].items():
        out('ERROR task %s: %s' % (label, reason))
    for tid, message in review['ignored'] + review['lint']:
        out('WARNING task %s: %s' % (tid, message))
    for label in rejections:
        if label not in review['rejected']:
            out('FIXED task %s: rejected by the loaded tasks file; this version no longer rejects it' % label)
    new = [t['id'] for _, t in review['valid'] if t['id'] not in existing]
    out('%s: %d entries, %d valid (%d new), %d rejected; state %s (read-only)' % (
        path, len(tasks), len(review['valid']), len(new), len(review['rejected']),
        cfg.state_dir if state is not None else 'not initialized'))
    return 1 if review['rejected'] else 0


def human_only_signals(text):
    for name in sorted(OPERATOR_NAMES, key=len, reverse=True):
        text = re.sub(r'\b%s\b' % re.escape(name), 'the operator', text, flags=re.I)
    return [label for label, pattern in HUMAN_ONLY_PATTERNS if pattern.search(text)]


def headless_proxy(text):
    match = HEADLESS_PROXY_RE.search(text)
    return match.group(0) if match else None


def human_verification_notes(acceptance):
    notes = []
    for index, text in enumerate(acceptance or [], 1):
        signals = human_only_signals(str(text))
        if signals and not headless_proxy(str(text)):
            notes.append({'criterion': str(index), 'signals': signals})
    return notes


def human_verification_note_text(notes):
    return '; '.join('criterion %s names %s' % (n['criterion'], ', '.join(n['signals'])) for n in notes)


def human_check_label(task_id, item):
    return '%s criterion %s%s (%s): %s' % (task_id, item['criterion'], ' ' + item['item'] if item.get('item') else '',
                                           item.get('basis'), item.get('reason'))


def human_verification_problem(acceptance, marks):
    seen, criteria = set(), set()
    for mark in marks:
        citation = str(mark.get('criterion') or '').strip()
        item = str(mark.get('item') or '').strip()
        if not re.fullmatch(r'[0-9]{1,6}', citation) or not 1 <= int(citation) <= len(acceptance):
            return 'human_verification criterion %r is not a 1-based acceptance index' % citation[:40]
        if not str(mark.get('reason') or '').strip():
            return 'human_verification for criterion %s needs a reason' % citation
        key = (int(citation), item.lower())
        if key in seen:
            return 'human_verification marks criterion %s %r twice' % (citation, item[:80])
        seen.add(key)
        if not item:
            criteria.add(int(citation))
        criterion = str(acceptance[int(citation) - 1])
        proxy = headless_proxy(criterion) or headless_proxy(item)
        if proxy:
            return ('human_verification marks criterion %s%s, whose own text names the headless proxy %r; verify it '
                    'headlessly instead' % (citation, ' item %r' % item[:80] if item else '', proxy))
        perceived = bool(item) and str(mark.get('basis') or '').strip().lower() in ('perception', 'taste', 'judgment', 'judgement')
        if not perceived and not human_only_signals(item or criterion):
            return ('human_verification %s names no human-only measure (operator hardware, frame rate, input latency, '
                    'subjective feel, real accounts or network)'
                    % ('item %r on criterion %s' % (item[:80], citation) if item else 'criterion %s' % citation))
    if len(criteria) * 2 > len(acceptance):
        return ('human_verification marks %d of %d acceptance criteria; at most half may be deferred to a human'
                % (len(criteria), len(acceptance)))
    return None


def parse_supervisor_message(text):
    text = text or ''
    signal = text.split('Unresolved findings:', 1)[0].strip()
    signal = re.sub(r'^Blocked again after escalation from [^\n]+?; no further automatic escalation\.\s*', '', signal)
    signal_lines = signal.splitlines()
    signal = signal_lines[0] if signal_lines else ''
    if signal.startswith('Answer with:') and len(signal_lines) > 1 and signal_lines[1].startswith('Worker question:'):
        signal = signal_lines[1]
    signal_kind = None
    if signal.startswith(('Worker question:', 'DISPUTE:')):
        signal_kind = 'product_question'
    elif 'HARNESS BUG' in signal:
        signal_kind = 'harness_bug'
    elif 'Review did not converge' in signal:
        signal_kind = 'non_convergence'
    event = next((kind for kind, prefix in MESSAGE_EVENT_PREFIXES.items() if text.startswith(prefix)), None)
    body = text[len(MESSAGE_EVENT_PREFIXES[event]):].lstrip() if event else text
    worker = re.search(r'(?:^|\n| \| )Worker question:[ \t]*', body)
    if not worker:
        worker = re.match(r'Blocked again after escalation[^\n]*? Worker question:[ \t]*', body)
    question = body[worker.end():] if worker else body
    kind = 'worker_question' if worker else None
    if body.startswith('HARNESS BUG:') or event == 'harness_bug':
        kind = 'harness_bug'
    elif event == 'operator_block':
        kind = 'operator_block'
    elif body.startswith(('Reached max review attempts', 'No valid independent review',
                          'Review requested revisions', 'Review did not converge')):
        kind = 'review_exhaustion'
    elif body.startswith(('Integration ', 'Approval does not match the pinned candidate',
                          'Stored review payload does not cleanly approve', 'Main advanced while a prior merge request',
                          'Build tree HEAD no longer equals approved', 'Build tree has tracked modifications after approval',
                          'Aborting the merge of main')) or re.match(r'PR #\d+ for ', body):
        kind = 'integration'
    answer = re.search(r'(?m)^(?:Blocked again after escalation[^\n]*?; no further automatic escalation\. )?Answer with:[ \t]*([^\n]+)', body)
    command = answer[1].strip() if answer else None
    if event == 'blocked' and worker and not command:
        preceding = body[:worker.start()].strip()
        command = preceding if preceding else None
    if not command:
        inline = re.search(r'\bAnswer with `([^`]+)`', question)
        command = inline[1] if inline else None
    recommendation_re = re.compile(r'(?:^|(?<=[.!?"\')\]])[ \t]+)(?:recommendation|recommended|i recommend)\b[ \t]*:?[ \t]*([^\n]*)', re.I | re.M)
    owned_re = re.compile(r'^[ \t]*owned paths needed[ \t]*:[ \t]*([^\n]+)$', re.I | re.M)
    config_re = re.compile(r'^[ \t]*operator config needed[ \t]*:[ \t]*([A-Za-z0-9_.-]+)[ \t]*[:=][ \t]*([^\n]+)$', re.I | re.M)
    fields_text = re.sub(r'[ \t]+(?=(?:Recommendation|Owned paths needed|Operator config needed):)', '\n', question, flags=re.I) if worker and event == 'blocked' else question
    recommendations = [m[1].strip() for m in recommendation_re.finditer(fields_text)]
    paths = []
    for match in owned_re.finditer(fields_text):
        for token in re.split(r'[,\s]+', match[1]):
            token = token.strip('`"\';')
            if token not in ('.', '..'):
                token = token.removesuffix('.')
            if token and token.lower() != 'and':
                paths.append(token)
    configs = [(m[1], m[2].strip()) for m in config_re.finditer(fields_text)]
    request_lines = []
    for line in filter(None, (line.strip() for line in fields_text.splitlines())):
        owned, config, recommendation = owned_re.fullmatch(line), config_re.fullmatch(line), recommendation_re.fullmatch(line)
        if owned:
            tokens = re.split(r',\s*|\s+and\s+', owned[1])
            valid = bool(tokens) and all(re.fullmatch(r'[A-Za-z0-9_.*?\[\]-]+(?:/[A-Za-z0-9_.*?\[\]-]+)*/?', p) for p in tokens)
            request_lines.append(('owned', owned[1], valid))
        elif config:
            request_lines.append(('config', (config[1], config[2].strip()), True))
        elif recommendation:
            request_lines.append(('recommendation', recommendation[1], True))
        else:
            request_lines.append(('prose', line, True))
    ids = re.findall(r'\bR[0-9]+-F[0-9]+\b', text)
    try:
        structured = json.loads(text)
    except ValueError:
        structured = None
    if isinstance(structured, list):
        ids = [f['id'] for f in structured if isinstance(f, dict) and isinstance(f.get('id'), str)]
    digest = re.fullmatch(r'(.*); (\S.*)', body, re.S) if event == 'digest' else None
    return {'kind': kind, 'event': event, 'body': body, 'question': question, 'answer_command': command,
            'block_signal': signal, 'block_signal_kind': signal_kind,
            'recommendation': (recommendations[0] or None) if recommendations else None,
            'recommendations': recommendations, 'requested_paths': list(dict.fromkeys(paths)),
            'config_requests': configs, 'request_lines': request_lines,
            'punch_list_ids': list(dict.fromkeys(ids)),
            'digest_summary': digest[1] if digest else body, 'digest_path': digest[2] if digest else None}


journal._parser = parse_supervisor_message


def supervisor_event(kind, body):
    separator = '' if kind in ('auto_answered', 'operator_block') else ' '
    return MESSAGE_EVENT_PREFIXES[kind] + separator + body


def block_question(kind, body, answer_command=None):
    if kind == 'worker_question':
        question = 'Worker question: ' + body
        return ('Answer with: %s\n' % answer_command if answer_command else '') + question
    if kind in ('harness_bug', 'operator_block'):
        return supervisor_event(kind, (': ' if kind == 'operator_block' else '') + body)
    if kind == 'review_exhaustion':
        return 'Review did not converge; ' + body
    if kind == 'integration':
        return 'Integration ' + body
    raise ValueError('unknown block kind %s' % kind)


def punch_list_message(findings):
    return json.dumps(findings)


def recommendation_of(question):
    return parse_supervisor_message(question)['recommendation']


def requested_owned_paths(question):
    return parse_supervisor_message(question)['requested_paths']


def infer_intervention_cause(command, task=None, owned_change=False):
    if owned_change or command == 'amend':
        return 'ownership'
    if command == 'withdraw-finding':
        return 'criterion'
    task = task or {}
    question = task.get('question') or ''
    message = parse_supervisor_message(question)
    if message['kind'] == 'harness_bug':
        return 'harness_bug'
    if question.startswith('DISPUTE:'):
        return 'criterion'
    if message['kind'] == 'worker_question':
        return 'worker_question'
    if (task.get('conflict') or {}).get('state') in ('pending', 'merging'):
        return 'conflict'
    if task.get('state') != 'blocked' and command != 'restore-attempt':
        return 'other'
    failures = task.get('failures') if isinstance(task.get('failures'), list) else []
    kind = str((failures[-1] or {}).get('kind') or '') if failures and isinstance(failures[-1], dict) else ''
    if kind == 'ownership':
        return 'ownership'
    if kind in CONFLICT_FAILURES:
        return 'conflict'
    if kind in FLAKY_FAILURES:
        return 'flaky'
    if kind in ENVIRONMENT_FAILURES or kind.startswith('prepare_'):
        return 'environment'
    return 'other'


def intervention_rows(db, since, until=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interventions'").fetchone():
        return []
    sql = 'SELECT at, project, task_id, command, cause, reason FROM interventions WHERE at>=?'
    args = [since]
    if until is not None:
        sql += ' AND at<?'
        args.append(until)
    rows = db.execute(sql + ' ORDER BY at, id', args).fetchall()
    return [dict(zip(('at', 'project', 'task_id', 'command', 'cause', 'reason'), tuple(r))) for r in rows]


def local_day_start(t, days_back=0):
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - days_back, 0, 0, 0, 0, 0, -1))


def intervention_days(rows, t, days):
    out = []
    for back in range(days - 1, -1, -1):
        start, end = local_day_start(t, back), local_day_start(t, back - 1)
        day = [r for r in rows if start <= r['at'] < end]
        causes = {}
        for r in day:
            causes[r['cause']] = causes.get(r['cause'], 0) + 1
        out.append({'day': time.strftime('%Y-%m-%d', time.localtime(start)), 'count': len(day),
                    'causes': dict(sorted(causes.items(), key=lambda kv: (-kv[1], kv[0])))})
    return out


def protected_mentions(text, protected, allowed=()):
    hits = []
    for token in re.findall(r'[\w.\-/]*[\w/]', text or ''):
        token = token[2:] if token.startswith('./') else token
        if not token or token in allowed:
            continue
        for pattern in protected:
            bare = pattern.rstrip('/')
            if (path_matches(token, pattern) or token.rstrip('/') == bare
                    or (not pattern.endswith('/') and '/' in pattern and token == bare.rsplit('/', 1)[1])):
                hits.append(token)
    return hits


def safe_config_request(key, change):
    if key != 'planner.brief':
        return False
    match = re.fullmatch(r'append "Read ([A-Za-z0-9_./-]+)\."', change)
    return bool(match and not owned_path_problem(match[1], ()))


def request_only_recommendation(recommendation, paths, configs):
    text = recommendation.strip().removesuffix('.')
    if text.lower() in ('yes', 'ok', 'okay', 'accept the listed requests'):
        return True
    text = re.sub(r'^(?:yes, |please )', '', text, flags=re.I)
    path_items = '|'.join(re.escape(p) for p in paths)
    if paths:
        path_list = r'(?:%s)(?:(?:, | and |, and )(?:%s))*' % (path_items, path_items)
        if re.fullmatch(r'(?:add|include|allow|own|extend ownership to|add owned paths:?|grant ownership of) '
                        + path_list, text, re.I):
            return True
    if configs:
        if text.lower() in ('add the line', 'append the line', 'record the config request'):
            return True
        if len(configs) == 1:
            key, change = configs[0]
            if text == '%s to %s' % (change, key):
                return True
    return False


def request_only_context(text, paths, configs, task_id):
    subjects = r'(?:%s|I|we|this task)' % re.escape(task_id)
    path_items = '|'.join(re.escape(p) for p in paths)
    path_list = r'(?:%s)(?:(?:, | and |, and )(?:%s))*' % (path_items, path_items)
    neutral = {'implemented a bounded change', 'needs additional owned paths', 'blocked pending ownership extension',
               'blocked pending the listed requests', 'the planner brief needs this line',
               'the planner brief is in the protected config'}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.removesuffix('.').lower() in neutral:
            if 'planner' not in line.lower() or configs:
                continue
        if request_only_recommendation(line, paths, configs):
            continue
        if paths and re.fullmatch(r'(?:can|may) ' + subjects + r' (?:also )?(?:own|change|edit) ' + path_list + r'\?', line, re.I):
            continue
        return False
    return True


def requested_config(question):
    return parse_supervisor_message(question)['config_requests']


def owned_path_problem(path, protected):
    if (not isinstance(path, str) or not path or path != path.strip() or path.startswith('/')
            or any(ord(c) < 32 or c == '\\' for c in path)
            or any(part in ('', '.', '..', '.git') for part in path.removesuffix('/').split('/'))):
        return 'unsafe owned path %r' % path
    bare = path.removesuffix('/')
    hit = [pat for pat in protected if bare == pat.rstrip('/') or bare.startswith(pat.rstrip('/') + '/')
           or pat.rstrip('/').startswith(bare + '/')]
    if hit:
        return 'owned path %s is protected (%s)' % (path, hit[0])
    return None


def normalized_owned_paths(paths, protected):
    owned, normalizations = [], []
    for path in dict.fromkeys(paths):
        normalized = path
        if isinstance(path, str) and (magic := re.search(r'[*?\[\]]', path)):
            literal = path[:magic.start()]
            normalized = literal.rsplit('/', 1)[0] + '/' if '/' in literal else ''
            if not normalized:
                raise SupervisorError('owned path %r normalizes to the repository root; task not changed' % path)
        problem = owned_path_problem(path, ()) or owned_path_problem(normalized, protected)
        if problem:
            detail = 'normalizing %r to %r: ' % (path, normalized) if path != normalized else ''
            raise SupervisorError('%s%s; task not changed' % (detail, problem))
        owned.append(normalized)
        if path != normalized:
            normalizations.append('%s -> %s' % (path, normalized))
    return list(dict.fromkeys(owned)), normalizations


def path_violations(paths, owned, protected, wt=None):

    bad = []
    for p in paths:
        if p.startswith('/') or '..' in p.split('/') or p.startswith('.git/') or p == '.git':
            bad.append('%s: unsafe path' % p)
            continue
        if any(path_matches(p, pat) for pat in protected):
            bad.append('%s: protected path' % p)
            continue
        if not any(path_matches(p, pat) for pat in owned):
            bad.append('%s: outside owned paths' % p)
            continue
        if wt is not None and os.path.islink(os.path.join(wt, p)):
            bad.append('%s: symlinks are not accepted' % p)
    return bad


def declared_scope(paths, owned, protected, extensions, refused, wt=None):
    reasons = {}
    for item in extensions or []:
        reason = ' '.join(str(item.get('reason') or '').split()) if isinstance(item, dict) else ''
        if reason and isinstance(item.get('path'), str):
            reasons.setdefault(item['path'], reason)
    stems = [o.rsplit('.', 1)[0] + '/' for o in owned if not o.endswith('/') and '.' in o.rsplit('/', 1)[-1]]
    for p in paths:
        if p not in reasons and any(p.startswith(stem) for stem in stems):
            reasons[p] = 'artifact beside an owned document (%s)' % next(s for s in stems if p.startswith(s))
    accepted = [{'path': p, 'reason': reasons[p]} for p in paths
                if p in reasons and p not in refused and not any(path_matches(p, pat) for pat in owned)]
    allowed = list(owned) + [e['path'] for e in accepted]
    hard, undeclared = [], []
    for p in paths:
        problem = path_violations([p], allowed, protected, wt)
        if not problem:
            continue
        if problem[0] != '%s: outside owned paths' % p:
            hard += problem
        elif p in refused:
            hard.append('%s: %s' % (p, refused[p]))
        else:
            undeclared.append(p)
    return hard, undeclared, accepted


def private_mount_path(wt, mount, create_parents=False):
    root = Path(wt).resolve()
    link = root / mount
    parent = root
    for part in Path(mount).parts[:-1]:
        parent = parent / part
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise SupervisorError('unsafe private_data mount parent: %s' % parent)
        if create_parents:
            parent.mkdir(exist_ok=True)
    return link


def remove_private_mount(wt, private_data):
    if not private_data:
        return
    link = private_mount_path(wt, private_data['mount'])
    if not os.path.lexists(link):
        return
    if not link.is_symlink() or os.readlink(link) != private_data['path']:
        raise SupervisorError('private_data mount replaced; preserving %s' % link)
    link.unlink()


def remove_stale_private_mount(wt, private_data):
    if not private_data:
        return
    try:
        link = private_mount_path(wt, private_data['mount'])
    except SupervisorError:
        return
    if link.is_symlink() and os.readlink(link) == private_data['path']:
        link.unlink()


def task_matches_prefixes(task, prefixes):
    return any(task['id'].startswith(prefix) or any(path.startswith(prefix) for path in task['owned_paths'])
               for prefix in prefixes)


def private_data_size(path):
    total = 0
    def onerror(error):
        raise error
    for root, dirs, files in os.walk(path, followlinks=False, onerror=onerror):
        for name in files:
            total += (Path(root) / name).lstat().st_size
    return total


def job_scratch_environment(worktree, job_id):
    if not re.fullmatch(r'[A-Za-z0-9._-]+', str(job_id)) or str(job_id) in ('.', '..'):
        raise SupervisorError('invalid scratch job id')
    tree = Path(worktree).absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        root = os.open(tree, flags)
        stack.callback(os.close, root)
        for parts in (('.runtime', 'tmp', str(job_id)), ('.runtime', 'npm-cache')):
            parent = root
            for part in parts:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
    tmp = str(tree / '.runtime' / 'tmp' / str(job_id)) + '/'
    return dict(TMPDIR=tmp, TMP=tmp, TEMP=tmp, npm_config_cache=str(tree / '.runtime/npm-cache') + '/')


def stale_tmp_directories(at):
    largest = []
    for path in TMP_ALERT_ROOT.iterdir():
        try:
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or at - info.st_mtime <= 7200:
                continue
            largest.append((path.name, private_data_size(path)))
        except FileNotFoundError:
            continue
    return sorted(largest, key=lambda item: (-item[1], item[0]))


@contextlib.contextmanager
def private_tasks_root(data, create=False):
    target = Path(data['path'])
    if target.resolve() != target or not target.is_dir():
        raise SupervisorError('private_data.path is missing or changed: %s' % target)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        root = os.open(target, flags)
        stack.callback(os.close, root)
        if create:
            try:
                os.mkdir('.tasks', mode=0o700, dir_fd=root)
            except FileExistsError:
                pass
        scratch = os.open('.tasks', flags, dir_fd=root)
        stack.callback(os.close, scratch)
        yield scratch


def private_task_dir(data, task_id):
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise SupervisorError('unsafe private_data task id: %s' % task_id)
    with private_tasks_root(data, create=True) as scratch:
        try:
            os.mkdir(task_id, mode=0o700, dir_fd=scratch)
        except FileExistsError:
            pass
        fd = os.open(task_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=scratch)
        os.close(fd)
    return str(Path(data['path']) / '.tasks' / task_id) + '/'




class Config:
    REQUIRED = ('project', 'repo', 'github_repo', 'base_branch', 'worktree_root', 'state_dir',
                'guard', 'providers', 'checks')

    def __init__(self, path, data=None):
        self.path = Path(path).resolve()
        data = self.path.read_bytes() if data is None else data
        self.digest = hashlib.sha256(data).hexdigest()
        raw = json.loads(data)
        missing = [k for k in self.REQUIRED if k not in raw]
        if missing:
            raise SupervisorError('config missing keys: %s' % ', '.join(missing))
        self.raw = raw
        self.project = raw['project']
        self.repo = Path(raw['repo']).expanduser().resolve()
        self.github_repo = raw['github_repo']
        self.base_branch = raw['base_branch']
        self.remote = raw.get('remote', 'origin')
        self.worktree_root = Path(raw['worktree_root']).expanduser().resolve()
        self.state_dir = Path(raw['state_dir']).expanduser().resolve()
        self.guard = raw['guard']
        self.providers = raw['providers']
        self.checks = raw['checks']
        self.docs_only_paths = raw.get('docs_only_paths', ['docs/', '*.md'] if self.project == 'autopilot' else [])
        if (not isinstance(self.docs_only_paths, list)
                or any(not isinstance(p, str) or not p.strip() or p.startswith('/')
                       or any(part in ('', '.', '..') for part in p.rstrip('/').split('/'))
                       for p in self.docs_only_paths)):
            raise SupervisorError('docs_only_paths must be a list of nonempty relative path patterns')
        self.game_check = raw.get('game_check', ['npm', 'run', 'check']) or None
        self.game_check_fast = raw.get('game_check_fast') or None
        if self.game_check_fast is not None and (not isinstance(self.game_check_fast, list)
                or not all(isinstance(a, str) and a.strip() for a in self.game_check_fast)):
            raise SupervisorError('game_check_fast must be a command array or null')
        self.display_name = str(raw.get('display_name', raw.get('project', 'project')))
        self.operator = str(raw.get('operator', 'the operator'))
        if self.operator.strip() and self.operator != 'the operator':
            OPERATOR_NAMES.add(self.operator.strip())
        self.worker_docs = list(raw.get('worker_docs', ['AGENTS.md', 'CLAUDE.md']))
        self.protected = list(raw.get('protected_paths', []))
        self.max_attempts = int(raw.get('max_attempts', 3))
        self.max_active = raw.get('max_active_per_provider', 0)
        if type(self.max_active) is not int or self.max_active < 0:
            raise SupervisorError('max_active_per_provider must be a nonnegative integer; 0 means unlimited')
        self.planning_low_watermark = raw.get('planning_low_watermark', 3)
        if type(self.planning_low_watermark) is not int or self.planning_low_watermark < 0:
            raise SupervisorError('planning_low_watermark must be a nonnegative integer')
        self.poll = float(raw.get('poll_seconds', 10))
        self.fetch_interval = raw.get('fetch_interval_seconds', 120)
        if type(self.fetch_interval) not in (int, float) or not 0 <= self.fetch_interval < float('inf'):
            raise SupervisorError('fetch_interval_seconds must be a finite nonnegative number; 0 disables it')
        self.main_behind_alert = raw.get('main_behind_alert_commits', 5)
        if type(self.main_behind_alert) is not int or self.main_behind_alert < 0:
            raise SupervisorError('main_behind_alert_commits must be a nonnegative integer; 0 disables it')
        self.rate_backoff = float(raw.get('rate_limit_backoff_seconds', 3600))
        self.guard_retry = float(raw.get('guard_retry_seconds', 5))
        self.guard_retries = int(raw.get('guard_retries', 5))
        self.infra_cooldown = float(raw.get('infra_cooldown_seconds', 300))
        self.check_timeout = float(raw.get('check_timeout_seconds', 1800))
        self.max_check_jobs = raw.get('max_check_jobs', 2)
        if type(self.max_check_jobs) is not int or self.max_check_jobs < 1:
            raise SupervisorError('max_check_jobs must be a positive integer')
        self.host_guard = raw.get('host_guard', True)
        if type(self.host_guard) is not bool:
            raise SupervisorError('host_guard must be true or false')
        self.gh = raw.get('gh', 'gh')
        self.git = raw.get('git', 'git')
        self.npm = raw.get('npm', 'npm')
        self.tool_paths = [str(Path(p).expanduser()) for p in raw.get('tool_paths', [])]
        self.job_timeouts = {'build': float(raw.get('build_timeout_seconds', 7200)),
                             'review': float(raw.get('review_timeout_seconds', 3600))}
        self.kill_grace = float(raw.get('kill_grace_seconds', 60))
        for key, default in (('stall_alert_seconds', 1200), ('stall_kill_seconds', 0)):
            value = raw.get(key, default)
            if type(value) not in (int, float) or not 0 <= value < float('inf'):
                raise SupervisorError('%s must be a finite nonnegative number; 0 disables it' % key)
        self.stall_alert = float(raw.get('stall_alert_seconds', 1200))
        self.stall_kill = float(raw.get('stall_kill_seconds', 0))
        self.claude_projects = claude_projects_dir(raw)
        self.pr_head_wait = float(raw.get('pr_head_wait_seconds', 30))
        self.pr_head_poll = float(raw.get('pr_head_poll_seconds', 3))
        self.network_review_paths = list(raw.get('network_review_paths', []))
        self.shared_paths = list(raw.get('shared_paths', ['docs/OPERATIONS.md', 'docs/RUNNER-LIMITATIONS.md',
                                                          'docs/WATCH-LOG.md', 'README.md']))
        self.allow_owned_overlap = raw.get('allow_owned_overlap', False) is True
        self.ownership_mode = raw.get('ownership_mode', 'declared' if self.allow_owned_overlap else 'strict')
        if self.ownership_mode not in ('strict', 'declared'):
            raise SupervisorError("ownership_mode must be 'strict' or 'declared'")
        self.health_interval = float(raw.get('health_interval_seconds', 300))
        self.idle_alert = float(raw.get('idle_alert_seconds', 1800))
        self.approved_alert = float(raw.get('approved_alert_seconds', 3600))
        self.integration_hold = raw.get('integration_hold_seconds', 0)
        if type(self.integration_hold) not in (int, float) or not 0 <= self.integration_hold < float('inf'):
            raise SupervisorError('integration_hold_seconds must be a finite nonnegative number')
        self.integration_lease = raw.get('integration_lease_seconds', 3600)
        if type(self.integration_lease) not in (int, float) or not 0 < self.integration_lease < float('inf'):
            raise SupervisorError('integration_lease_seconds must be a finite positive number')
        autonomy = raw.get('autonomy', {})
        if not isinstance(autonomy, dict):
            raise SupervisorError('autonomy must be an object')
        self.answer_worker_questions = autonomy.get('answer_worker_questions', True)
        if 'selfhost_config' in autonomy and (not isinstance(autonomy['selfhost_config'], str)
                or not Path(autonomy['selfhost_config']).expanduser().is_absolute()):
            raise SupervisorError('autonomy.selfhost_config must be an absolute config path')
        if 'assume_low_risk_decisions' in raw and type(raw['assume_low_risk_decisions']) is not bool:
            raise SupervisorError('assume_low_risk_decisions must be true or false')
        if type(self.answer_worker_questions) is not bool:
            raise SupervisorError('autonomy.answer_worker_questions must be true or false')
        self.operator_config_keys = autonomy.get('operator_config_keys', ['planner.brief'])
        if not isinstance(self.operator_config_keys, list) or any(
                not isinstance(k, str) or not k or k.split('.')[0] in SAFETY_CONFIG_KEYS for k in self.operator_config_keys):
            raise SupervisorError('autonomy.operator_config_keys must list non-safety config keys')
        self.incident_alert = int(raw.get('incident_alert_count', 3))
        self.worktree_alert = int(raw.get('worktree_alert_count', 30))
        self.tmp_alert_gb = raw.get('tmp_alert_gb', 1)
        if type(self.tmp_alert_gb) not in (int, float) or not 0 <= self.tmp_alert_gb < float('inf'):
            raise SupervisorError('tmp_alert_gb must be a finite nonnegative number')
        self.guard_registry = Path(raw.get('guard_registry', '~/.local/share/worktree-guard/registry.json')).expanduser()
        self.worker_secrets = raw.get('worker_secrets', {})
        self.secret_roots = [str(self.repo), str(self.worktree_root)]
        if not isinstance(self.worker_secrets, dict):
            raise SupervisorError('worker_secrets must be an object')
        for name, entry in self.worker_secrets.items():
            if (not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) or name in ENV_ALLOW or name.startswith(ENV_ALLOW_PREFIX)
                    or PROVIDER_PREFIX_RE.match(name) or name.startswith(('AWS_', 'AZURE_', 'GOOGLE_', 'GEMINI_', 'BEDROCK_'))
                    or name in ('BASH_ENV', 'ENV', 'ZDOTDIR', 'NODE_OPTIONS', 'PYTHONPATH', 'PYTHONHOME', 'LD_PRELOAD')
                    or name.startswith('DYLD_')):
                raise SupervisorError('worker_secrets contains a reserved or invalid environment name')
            if (not isinstance(entry, dict) or set(entry) - {'file', 'for', 'jobs'}
                    or not isinstance(entry.get('file'), str) or not Path(entry['file']).is_absolute()):
                raise SupervisorError('worker secret %s requires an absolute file path' % name)
            scopes, jobs = entry.get('for'), entry.get('jobs', ['build'])
            if not isinstance(scopes, list) or any(not isinstance(s, str) or not s.strip() for s in scopes):
                raise SupervisorError('worker secret %s requires a for list of task IDs or owned-path prefixes' % name)
            if not isinstance(jobs, list) or any(job not in ('build', 'review') for job in jobs):
                raise SupervisorError('worker secret %s jobs must list build or review' % name)
            self.worker_secrets[name] = dict(entry, jobs=jobs)
        worker_secret_env(self.worker_secrets, self.secret_roots)
        scratch = raw.get('scratch_dirs', [])
        if not isinstance(scratch, list) or not all(isinstance(p, str) for p in scratch):
            raise SupervisorError('scratch_dirs must be a list of relative paths')
        self.scratch_dirs = []
        bundle = raw.get('bundle') or {}
        bundle_source = bundle.get('source')
        for p in scratch:
            parts = [x for x in p.strip().split('/') if x]
            if (not parts or p.startswith('/') or any(x in ('.', '..', '.git') for x in parts)):
                raise SupervisorError('scratch_dirs entry %r must be a relative path inside the worktree' % p)
            rel = '/'.join(parts)
            if bundle_source is not None:
                source = Path(os.path.abspath(self.repo / bundle_source))
                target = self.repo / rel
                if source == target or source in target.parents or target in source.parents:
                    raise SupervisorError('scratch_dirs entry %r overlaps bundle.source %r; keep bundle output for export'
                                          % (p, bundle_source))
            self.scratch_dirs.append(rel)
        self.min_free_gb = float(raw.get('min_free_gb', 10))
        self.digest_hour = int(raw.get('digest_hour', 7))
        journal_config = raw.get('journal', 'docs/journal')
        self.journal_path = 'docs/journal' if journal_config is True else journal_config
        if self.journal_path is not False and not journal.safe_path(self.journal_path):
            raise SupervisorError('journal must be false or a safe repository-relative directory')
        self.memory_max_lines = raw.get('memory_max_lines', 150)
        if type(self.memory_max_lines) is not int or self.memory_max_lines < 1:
            raise SupervisorError('memory_max_lines must be a positive integer')
        self.owner = raw.get('owner', 'autopilot:%s' % self.project)
        tf = raw.get('tasks_file', 'tasks.json')
        self.tasks_file = (self.path.parent / tf).resolve()
        self.billing_ok = raw.get('billing') == 'subscription-login-only' and raw.get('api_fallback') is False
        for inside in (self.repo, self.worktree_root):
            if self.state_dir == inside or inside in self.state_dir.parents:
                raise SupervisorError('state_dir must be outside %s' % inside)
        self.private_data = raw.get('private_data')
        if self.private_data is not None:
            data = self.private_data
            if not isinstance(data, dict) or not isinstance(data.get('path'), str) or not Path(data['path']).is_absolute():
                raise SupervisorError('private_data.path must be an absolute directory outside repo/worktrees/state')
            target = Path(data['path']).resolve()
            for inside in (self.repo, self.worktree_root, self.state_dir):
                if target == inside or inside in target.parents or target in inside.parents:
                    raise SupervisorError('private_data.path must not overlap %s' % inside)
            mount = data.get('mount')
            if not isinstance(mount, str) or not mount or Path(mount).is_absolute() or any(
                    part in ('', '.', '..', '.git') for part in mount.split('/')) or '\0' in mount:
                raise SupervisorError('private_data.mount must be a safe relative file path')
            writable = data.get('writable_for')
            if not isinstance(writable, list) or any(not isinstance(p, str) or not p.strip() for p in writable):
                raise SupervisorError('private_data.writable_for must be a list of nonempty prefixes')
            self.private_data = dict(path=str(target), mount=mount, writable_for=writable)
            budget = data.get('budget_gb', 5)
            if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0 < budget < float('inf'):
                raise SupervisorError('private_data.budget_gb must be a finite positive number')
            if 'budget_gb' in data:
                self.private_data['budget_gb'] = budget
            if 'mount_for' in data:
                mount_for = data['mount_for']
                if not isinstance(mount_for, list) or any(not isinstance(p, str) or not p.strip() for p in mount_for):
                    raise SupervisorError('private_data.mount_for must be a list of nonempty prefixes')
                self.private_data['mount_for'] = mount_for
            if 'network_for' in data:
                network_for = data['network_for']
                if not isinstance(network_for, list) or any(not isinstance(p, str) or not p.strip() for p in network_for):
                    raise SupervisorError('private_data.network_for must be a list of nonempty prefixes')
                self.private_data['network_for'] = network_for

    def environment(self):
        return {name: getattr(self, name) for name in
                ('private_data', 'host_guard', 'tool_paths', 'providers', 'network_review_paths', 'git', 'npm')}

    def load_tasks(self):
        tasks = parse_tasks_file(self.tasks_file.read_bytes())
        _, rejected = task_definition_problems(tasks, self.providers, self.protected)
        if rejected:
            label, reason = next(iter(rejected.items()))
            raise SupervisorError('task %s rejected: %s' % (label, reason))
        return tasks




SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, ord INTEGER, title TEXT, provider TEXT, depends_on TEXT,
  owned_paths TEXT, acceptance TEXT,
  state TEXT NOT NULL CHECK(state IN ('queued','building','review_pending','reviewing','approved','integrating','done','blocked','superseded')),
  attempt INTEGER DEFAULT 0, review_attempt INTEGER DEFAULT 0, integration_attempt INTEGER DEFAULT 0,
  infra_failures INTEGER DEFAULT 0,
  base_sha TEXT, candidate_sha TEXT, reviewed_sha TEXT, approved_sha TEXT, merged_sha TEXT,
  branch TEXT, build_worktree TEXT, review_worktree TEXT, review_branch TEXT, tree_seq INTEGER DEFAULT 0,
  pr_number INTEGER, pr_url TEXT, integration_phase TEXT,
  cooldown_until REAL DEFAULT 0, question TEXT,
  failures TEXT DEFAULT '[]', findings TEXT DEFAULT '[]', retained TEXT DEFAULT '[]',
  last_build_result TEXT, last_review_result TEXT, check_evidence TEXT, updated_at REAL, escalation TEXT, hold_reason TEXT, superseded_by TEXT DEFAULT '[]', approved_at REAL, conflict TEXT,
  punch_list TEXT DEFAULT '[]', review_history TEXT DEFAULT '[]', split_plan TEXT, candidate_dependency TEXT, repair TEXT,
  scope_extensions TEXT DEFAULT '[]', priority INTEGER, merge_order_at REAL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, provider TEXT, attempt INTEGER,
  state TEXT, job_dir TEXT, worktree TEXT, base_sha TEXT, candidate_sha TEXT,
  pid INTEGER, proc_start TEXT, created_at REAL, started_at REAL, finished_at REAL, outcome TEXT,
  counted INTEGER DEFAULT 0, process_errors INTEGER DEFAULT 0, note TEXT, decision TEXT,
  activity_at REAL, activity_cpu REAL);
CREATE TABLE IF NOT EXISTS providers(
  name TEXT PRIMARY KEY, cooldown_until REAL DEFAULT 0, auth_blocked INTEGER DEFAULT 0, question TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, task_id TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, task_id TEXT, source TEXT,
  scope TEXT, text TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS followups(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, task_id TEXT, sha TEXT,
  severity TEXT, file TEXT, detail TEXT, state TEXT DEFAULT 'open', UNIQUE(task_id, detail));
CREATE TABLE IF NOT EXISTS checks(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, key TEXT,
  job_id INTEGER, state TEXT, check_dir TEXT, worktree TEXT, disposable INTEGER DEFAULT 0, pid INTEGER,
  proc_start TEXT, created_at REAL, started_at REAL, finished_at REAL, outcome TEXT, reruns INTEGER DEFAULT 0,
  dispatch_ticks INTEGER DEFAULT 0, tree_id TEXT, commands TEXT, environment_digest TEXT,
  reused_from INTEGER, saved_seconds REAL DEFAULT 0, reusable INTEGER DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS checks_one_per_task ON checks(task_id) WHERE state IN ('running','finished');
CREATE TABLE IF NOT EXISTS interventions(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, project TEXT,
  task_id TEXT, command TEXT NOT NULL, cause TEXT NOT NULL, reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS interventions_at ON interventions(at);
"""
JSON_FIELDS = ('depends_on', 'owned_paths', 'acceptance', 'failures', 'findings', 'retained',
               'last_build_result', 'last_review_result', 'check_evidence', 'escalation', 'superseded_by', 'conflict',
               'punch_list', 'review_history', 'split_plan', 'candidate_dependency', 'repair', 'scope_extensions')


SUPERVISOR_PARTS = ('state', 'workspace', 'setup', 'scheduling', 'launch', 'main_sync', 'review', 'jobs', 'checks', 'integration', 'operator')


def include_supervisor_parts(namespace):
    for name in SUPERVISOR_PARTS:
        path = SCRIPT.parent / 'supervisor' / ('%s.py' % name)
        exec(compile(path.read_text(), str(path), 'exec'), namespace)


include_supervisor_parts(globals())


class Supervisor(StateMixin, WorkspaceMixin, SetupMixin, SchedulingMixin, LaunchMixin, MainSyncMixin, ReviewMixin, JobsMixin, ChecksMixin, IntegrationMixin, OperatorMixin):
    pass



def cmd_job(job_dir):

    jd = Path(job_dir)
    meta = read_json(jd / 'meta.json')
    worker_secret_env(meta.get('worker_secrets', {}), meta.get('secret_roots', []))
    me = os.getpid()
    write_json(jd / 'started.json', {'pid': me, 'start': proc_start(me), 'at': now()})
    cmd = [meta['guard'], 'run', '--path', meta['worktree'], '--owner', meta['owner'], '--task', meta['task'],
           '--', sys.executable, str(SCRIPT), '_exec', '--job-dir', str(jd)]
    with captured_output(jd / 'guard.log', 'ab') as glog:
        try:
            rc = subprocess.call(cmd, stdin=subprocess.DEVNULL, stdout=glog, stderr=subprocess.STDOUT,
                                 env=dict(child_env(), **job_scratch_environment(meta['worktree'], 'model-%s' % meta.get('job_id', jd.name))), cwd=str(jd))
        except OSError as e:
            glog.write(('failed to start worktree-guard: %s\n' % e).encode())
            rc = 127
    write_json(jd / 'exit.json', {'returncode': rc, 'at': now()})
    return 0


def stop_command_group(p, grace, start=None):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if p.poll() is None or group_state(p.pid, start) is True:
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.monotonic() + grace
        while True:
            if p.poll() is not None and not group_alive(p.pid, start):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
    p.wait()
    while group_alive(p.pid, start):
        if group_state(p.pid, start) is True:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.5)


def start_check_command(cd, index, cwd, out):
    meta = read_json(Path(cd) / 'meta.json') or {}
    environment = dict(meta.get('environment') or child_env())
    environment.update(job_scratch_environment(cwd, 'check-%s' % meta.get('check_id', Path(cd).name)))
    ready, go = os.pipe()
    try:
        try:
            p = subprocess.Popen([sys.executable, '-I', str(SCRIPT), '_launch', '--check-dir', str(cd),
                                  '--index', str(index), '--fd', str(ready)],
                                 cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True, pass_fds=(ready,), env=environment)
        finally:
            os.close(ready)
        try:
            began = proc_start(p.pid)
            if not began or lstart_seconds(began) is None:
                raise RuntimeError('check command %d has no verified process start identity' % index)
            write_json(cd / 'command.json', {'pid': p.pid, 'start': began, 'index': index, 'at': now()})
            os.write(go, b'1')
        except OSError as e:
            raise RuntimeError('check command %d not started: %s' % (index, e)) from e
    finally:
        os.close(go)
    return p, began


def cmd_launch(check_dir, index, fd):
    try:
        signal_ok = os.read(fd, 1) == b'1'
    finally:
        os.close(fd)
    cd = Path(check_dir)
    record = read_json(cd / 'command.json') or {}
    meta = read_json(cd / 'meta.json') or {}
    commands = meta.get('commands') or []
    if (not signal_ok or record.get('pid') != os.getpid() or not record.get('start')
            or record.get('index') != index or index < 0 or index >= len(commands)):
        return 125
    for name in ('SIGPIPE', 'SIGXFSZ'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    command = [str(part) for part in commands[index]]
    game = meta.get('game_check') or {}
    if game.get('index') == index and game.get('mode') == 'fast':
        base = game.get('base_ref')
        if not isinstance(base, str) or not SHA_RE.fullmatch(base):
            sys.stderr.write('fast game check requires the exact task base SHA\n')
            return 125
        os.environ['BASE_REF'] = base
    env = os.environ.copy()
    if meta.get('sandbox'):
        command = meta['sandbox'] + command
        env = child_env()
        env['CI'] = '1'
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        if meta.get('host_guard'):
            env = hostguard.worker_env(env, Path(meta['host_guard']))
    try:
        if meta.get('sandbox'):
            os.execvpe(command[0], command, env)
        else:
            os.execvp(command[0], command)
    except OSError as e:
        sys.stderr.write('%s\n' % e)
        sys.stderr.flush()
    return 127


def cmd_check(check_dir):
    cd = Path(check_dir)
    meta = read_json(cd / 'meta.json')
    worker_secret_env(meta.get('worker_secrets', {}), meta.get('secret_roots', []))
    me = os.getpid()
    began = proc_start(me)
    if not began or lstart_seconds(began) is None:
        raise RuntimeError('check runner has no verified process start identity')
    write_json(cd / 'started.json', {'pid': me, 'start': began, 'at': now()})
    timeout = float(meta['timeout'])
    grace = min(float(meta.get('kill_grace', 60)), 60.0)
    evidence, ok = [], True
    with open(cd / 'checks.log', 'a') as log:
        for i, command in enumerate(meta['commands']):
            start = now()
            output = cd / ('command-%d.out' % i)
            timed_out = False
            with captured_output(output) as out:
                try:
                    p, began = start_check_command(cd, i, meta['cwd'], out)
                except OSError as e:
                    out.write(str(e).encode())
                    rc = 127
                else:
                    deadline = time.monotonic() + timeout
                    try:
                        rc = p.wait(timeout=timeout)
                        while group_alive(p.pid, began):
                            if time.monotonic() >= deadline:
                                raise subprocess.TimeoutExpired(command, timeout)
                            time.sleep(0.1)
                    except subprocess.TimeoutExpired:
                        stop_command_group(p, grace, began)
                        rc, timed_out = 124, True
            text = redact(read_text(output) + ('\ntimed out after %ss' % timeout if timed_out else ''))
            log.write(redact('$ %s\nrc=%s\n%s\n' % (' '.join(command), rc, text)))
            log.flush()
            item = {'command': redact(' '.join(command)), 'rc': rc, 'seconds': round(now() - start, 1), 'tail': text[-3000:]}
            if rc != 0:
                item['failed_tests'] = failed_test_names(text)
            game = meta.get('game_check') or {}
            if game.get('index') == i:
                item['check_mode'] = game['mode']
            if timed_out:
                item['timed_out'] = True
            evidence.append(item)
            if rc != 0:
                ok = False
                break
    write_json(cd / 'result.json', {'ok': ok, 'evidence': evidence, 'at': now()})
    return 0


def cmd_exec(job_dir):

    jd = Path(job_dir)
    meta = read_json(jd / 'meta.json')
    secrets = worker_secret_env(meta.get('worker_secrets', {}), meta.get('secret_roots', []),
                                {'id': meta['task'], 'owned_paths': meta.get('owned_paths', [])}, meta['kind'])
    me = os.getpid()
    write_json(jd / 'launched.json', {'pid': me, 'start': proc_start(me), 'at': now()})
    with contextlib.ExitStack() as stack:
        stdin = stack.enter_context(open(jd / 'prompt.txt', 'rb'))
        out = stack.enter_context(captured_output(jd / 'stdout.log'))
        err = stack.enter_context(captured_output(jd / 'stderr.log'))
        try:
            env = child_env()
            env.update(job_scratch_environment(meta['worktree'], 'model-%s' % meta.get('job_id', jd.name)))
            if meta.get('host_guard'):
                env = hostguard.worker_env(env, hostguard.install(meta['host_guard']))
            env.update(secrets)
            if meta.get('private_task_dir'):
                env['PRIVATE_TASK_DIR'] = meta['private_task_dir']
            p = subprocess.Popen(meta['argv'], stdin=stdin, stdout=out, stderr=err, cwd=meta['worktree'], env=env)
        except OSError as e:
            err.write(('failed to start provider: %s\n' % e).encode())
            rc = 127
        else:
            write_json(jd / 'provider.json', {'pid': p.pid, 'start': proc_start(p.pid), 'at': now()})
            rc = p.wait()
        try:
            remove_private_mount(meta['worktree'], meta.get('private_data'))
        except (SupervisorError, OSError) as e:
            err.write(('private_data cleanup failed: %s\n' % e).encode())
            rc = rc or 1
    if meta.get('result_from_stdout'):
        for line in read_text(jd / 'stdout.log').splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            item = event.get('item') if isinstance(event, dict) else None
            if isinstance(event, dict) and event.get('type') == 'item.completed' and isinstance(item, dict) and item.get('type') == 'agent_message':
                text = item.get('text')
                if isinstance(text, str):
                    (jd / 'result.json').write_text(redact(text))
    write_json(jd / 'provider_exit.json', {'returncode': rc, 'at': now()})
    return rc




def run_loop(sup, once):
    stop = {'flag': False}

    def handler(signum, frame):
        stop['flag'] = True
    if not once:
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
    if once:
        sup.tick()
        sup.print_status()
        return 0
    sup.event(None, 'supervisor started pid %d' % os.getpid())
    previous = read_json(sup.state_dir / 'heartbeat.json')
    if previous and now() - float(previous.get('at', 0)) > 300:
        sup.event(None, 'supervisor was not running for %d min' % ((now() - float(previous['at'])) // 60))
    awake = getattr(time, 'CLOCK_UPTIME_RAW', None)
    last_wall = now()
    last_awake = time.clock_gettime(awake) if awake is not None else None
    last_milestone = None
    restart = False
    while not stop['flag']:
        try:
            if last_awake is not None:
                wall, up = now(), time.clock_gettime(awake)
                slept = (wall - last_wall) - (up - last_awake)
                if slept > 120:
                    sup.event(None, 'Mac was asleep for %d min' % (slept // 60))
                last_wall, last_awake = wall, up
            sup.sync_tick()
            sup.tick()
            sup.health_tick()
            sup.write_heartbeat()
            m = sup.status_data()['milestone']
            if m != last_milestone:
                sup.event(None, m)
                last_milestone = m
        except Exception:
            sup.event(None, 'tick error: %s' % traceback.format_exc()[-3000:])
        try:
            if sup.restart_due():
                restart = True
                break
        except Exception:
            sup.event(None, 'restart check error: %s' % traceback.format_exc()[-3000:])
        deadline = now() + sup.cfg.poll
        while not stop['flag'] and now() < deadline:
            time.sleep(min(0.5, sup.cfg.poll))
    live = sup.live_jobs()
    checks = sup.running_checks()
    sup.event(None, ('supervisor restarting for config change' if restart else 'supervisor stopping') + '; %d live job(s) and %d check job(s) left running and recoverable: %s'
              % (len(live), len(checks), ', '.join(['%s/%s pid %s' % (j['task_id'], j['kind'], j['pid']) for j in live] +
                                                   ['%s/%s check pid %s' % (c['task_id'], c['kind'], c['pid']) for c in checks])))
    return RESTART_EXIT if restart else 0


def cmd_interventions(configs, days, as_json=False):
    if days < 1:
        print('autopilot: --days must be at least 1', file=sys.stderr)
        return 2
    t = now()
    rows, errors = [], []
    for path in configs:
        try:
            cfg = Config(path)
            dbfile = cfg.state_dir / 'autopilot.sqlite3'
            if not dbfile.is_file():
                raise SupervisorError('state not initialized (%s)' % dbfile)
            db = sqlite3.connect('file:%s?mode=ro' % dbfile.as_posix().replace('?', '%3f').replace('#', '%23'),
                                 uri=True, timeout=10)
            try:
                rows += [dict(r, project=r['project'] or cfg.project)
                         for r in intervention_rows(db, local_day_start(t, days - 1))]
            finally:
                db.close()
        except (SupervisorError, OSError, ValueError, sqlite3.Error) as e:
            errors.append('%s: %s' % (path, e))
    rows.sort(key=lambda r: r['at'])
    causes = {}
    for r in rows:
        causes[r['cause']] = causes.get(r['cause'], 0) + 1
    report = {'days': intervention_days(rows, t, days), 'total': len(rows),
              'causes': dict(sorted(causes.items(), key=lambda kv: (-kv[1], kv[0]))),
              'projects': sorted({r['project'] for r in rows}), 'errors': errors}
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print('Interventions in the last %d day(s): %d' % (days, len(rows)))
        print('By cause:')
        for cause, n in report['causes'].items() or [('none', 0)]:
            print('  %-16s %d' % (cause, n))
        print('By day:')
        for d in report['days']:
            print('  %s  %3d  %s' % (d['day'], d['count'], ', '.join('%s %d' % kv for kv in d['causes'].items())))
        by_project = {}
        for r in rows:
            by_project[r['project']] = by_project.get(r['project'], 0) + 1
        if by_project:
            print('By project: %s' % ', '.join('%s %d' % kv for kv in sorted(by_project.items())))
    for e in errors:
        print('autopilot: %s' % redact(e), file=sys.stderr)
    return 1 if errors else 0


def cmd_tell(config, text):
    harness = str(Path(__file__).resolve().parent)
    if harness not in sys.path:
        sys.path.insert(0, harness)
    import continuous
    return continuous.main(['--config', config, 'tell', '--'] + text)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='autopilot.py', description='Autonomous development supervisor')
    ap.add_argument('--config', action='append')
    sub = ap.add_subparsers(dest='command')
    sub.add_parser('doctor')
    pf_cli = sub.add_parser('preflight')
    pf_cli.add_argument('--as-check', action='store_true')
    sub.add_parser('init')
    vt = sub.add_parser('validate-tasks')
    vt.add_argument('path', nargs='?')
    s = sub.add_parser('status')
    s.add_argument('--json', action='store_true')
    r = sub.add_parser('run')
    r.add_argument('--once', action='store_true')
    pause = sub.add_parser('pause')
    pause.add_argument('--reason')
    sub.add_parser('lessons')
    sub.add_parser('followups')
    sub.add_parser('digest')
    recovery = sub.add_parser('queue-unblock')
    recovery.add_argument('--file', required=True)
    tell = sub.add_parser('tell')
    tell.add_argument('text', nargs='+')
    rs = sub.add_parser('resume')
    rs.add_argument('--provider')
    rs.add_argument('--task')
    rs.add_argument('--reason')
    an = sub.add_parser('answer')
    an.add_argument('task')
    an.add_argument('text', nargs='?', default='')
    an.add_argument('--add-owned', action='extend', nargs='+', default=[])
    an.add_argument('--accept-recommendation', action='store_true')
    an.add_argument('--reason')
    for name in ('block', 'supersede', 'hold', 'release'):
        control = sub.add_parser(name)
        control.add_argument('task')
        control.add_argument('--reason', required=name != 'release')
        if name == 'supersede':
            control.add_argument('--by', nargs='+', required=True)
    withdraw = sub.add_parser('withdraw-finding')
    withdraw.add_argument('task')
    withdraw.add_argument('--finding', required=True)
    withdraw.add_argument('--reason', required=True)
    amend = sub.add_parser('amend')
    amend.add_argument('task')
    amend.add_argument('--add-owned', action='extend', nargs='+', default=[])
    amend.add_argument('--remove-owned', action='extend', nargs='+', default=[])
    amend.add_argument('--reason')
    restore = sub.add_parser('restore-attempt')
    restore.add_argument('task')
    restore.add_argument('--reason', required=True)
    restore.add_argument('--kind', choices=sorted(ATTEMPT_COLUMNS), default='build')
    note = sub.add_parser('note')
    note.add_argument('task')
    note.add_argument('text', nargs='+')
    for name in OPERATOR_COMMANDS:
        sub.choices[name].add_argument('--cause', choices=INTERVENTION_CAUSES)
    sweep = sub.add_parser('sweep-build-output')
    sweep.add_argument('--dry-run', action='store_true')
    iv = sub.add_parser('interventions')
    iv.add_argument('--days', type=int, default=7)
    iv.add_argument('--json', action='store_true')
    for name in ('_job', '_exec'):
        j = sub.add_parser(name)
        j.add_argument('--job-dir', required=True)
    c = sub.add_parser('_check')
    c.add_argument('--check-dir', required=True)
    pf = sub.add_parser('_preflight')
    pf.add_argument('--check-dir', required=True)
    launch = sub.add_parser('_launch')
    launch.add_argument('--check-dir', required=True)
    launch.add_argument('--index', type=int, required=True)
    launch.add_argument('--fd', type=int, required=True)
    args = ap.parse_args(argv)
    if args.command == '_preflight':
        cd = Path(args.check_dir)
        sup = Supervisor(cd / 'config.json')
        try:
            return 0 if sup.preflight(cd)['ok'] else 1
        finally:
            sup.close()
    if args.command == '_check':
        return cmd_check(args.check_dir)
    if args.command == '_launch':
        return cmd_launch(args.check_dir, args.index, args.fd)
    if args.command == '_job':
        return cmd_job(args.job_dir)
    if args.command == '_exec':
        return cmd_exec(args.job_dir)
    if not args.command or not args.config:
        ap.error('--config and COMMAND are required')
    if args.command == 'interventions':
        return cmd_interventions(args.config, args.days, args.json)
    if len(args.config) > 1:
        ap.error('only interventions accepts more than one --config')
    config = args.config[0]
    if args.command == 'tell':
        return cmd_tell(config, args.text)
    if args.command == 'validate-tasks':
        try:
            return validate_tasks_command(Config(config), args.path)
        except SupervisorError as e:
            print('autopilot: %s' % redact(e), file=sys.stderr)
            return 2
    sup = None
    try:
        sup = Supervisor(config, verbose=args.command == 'run')
        if args.command == 'doctor':
            return 0 if sup.doctor() else 1
        if args.command == 'preflight':
            sup.open_db(create=True)
            cd = sup.new_preflight(sup.cfg)
            report = sup.preflight(cd, as_check=args.as_check)
            print('preflight %s; report: %s' % ('PASS' if report['ok'] else 'FAIL', cd / 'report.json'))
            for item in report['evidence']:
                if item.get('rc') != 0:
                    print('%s (rc=%s)\n%s' % (item['command'], item['rc'], item['tail']))
            print('cleanup: %s' % report['cleanup'])
            return 0 if report['ok'] else 1
        if args.command == 'init':
            sup.acquire_lock()
            n = sup.init()
            print('initialized %d tasks in %s' % (n, sup.state_dir))
            for label, entry in sup.tasks_rejected().items():
                print('rejected %s: %s' % (label, entry['reason']))
            return 0
        sup.open_db()
        if args.command == 'queue-unblock':
            try:
                print(sup.queue_unblock(json.loads(Path(args.file).read_text())))
            except (OSError, ValueError) as exc:
                raise SupervisorError(str(exc)) from exc
            return 0
        if args.command == 'status':
            sup.print_status(args.json)
            return 0
        if args.command == 'lessons':
            for r in sup.db.execute('SELECT id, at, task_id, source, text FROM lessons ORDER BY id').fetchall():
                print('%d  %s  %s/%s  %s' % (r['id'], iso(r['at']), r['task_id'], r['source'], r['text']))
            return 0
        if args.command == 'digest':
            path, summary = sup.build_digest()
            print(path.read_text(), end='')
            return 0
        if args.command == 'followups':
            for f in sup.open_followups(10000):
                print('%d  %s  %s  %s  %s' % (f['id'], f['task_id'], f['severity'], f['file'] or '-', f['detail'][:300]))
            return 0
        if args.command in OPERATOR_COMMANDS:
            print(sup.operator_command(args))
            return 0
        if args.command == 'sweep-build-output':
            for line in sup.sweep_build_output(apply=not args.dry_run):
                print(redact(line))
            return 0
        if args.command == 'run':
            if not sup.cfg.billing_ok:
                raise SupervisorError('config must declare billing subscription-login-only and api_fallback false')
            sup.acquire_lock()
            os.chdir(str(sup.state_dir))
            return run_loop(sup, args.once)
    except (SupervisorError, sqlite3.OperationalError) as e:
        print('autopilot: %s' % redact(e), file=sys.stderr)
        return 2
    finally:
        if sup is not None:
            sup.close()
    return 1


if __name__ == '__main__':
    sys.exit(main())
