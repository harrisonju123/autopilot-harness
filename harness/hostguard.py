from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

ADVICE = ('launching host apps is not allowed for autopilot workers. Use chrome-headless-shell with a throwaway '
          '--user-data-dir (add --remote-debugging-pipe inside the Codex sandbox) instead of open, osascript or '
          'anything under /Applications.')
SHIMS = ('open', 'osascript')
SHELLS = ('sh', 'bash', 'zsh', 'dash', 'ksh')
PREFIX_OPTIONS = {
    'env': ('uPSLUC', ('unset', 'chdir', 'split-string')),
    'nice': ('n', ('adjustment',)),
    'sudo': ('ugCDhprtTU', ('user', 'group', 'close-from', 'chdir', 'host', 'prompt', 'role', 'type',
                            'command-timeout', 'other-user')),
    'time': ('of', ('output', 'format')),
    'caffeinate': ('tw', ()),
    'exec': ('a', ()),
    'timeout': ('sk', ('signal', 'kill-after')),
    'gtimeout': ('sk', ('signal', 'kill-after')),
    'nohup': ('', ()),
    'command': ('', ()),
    'builtin': ('', ()),
    'noglob': ('', ()),
    'nocorrect': ('', ()),
}
POSITIONAL = {'timeout': 1, 'gtimeout': 1}
KEYWORDS = ('then', 'do', 'else', 'elif', 'if', 'while', 'until', '!', '{', '}', '(', ')')
ASSIGNMENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
SHELL_C_RE = re.compile(r'^-[A-Za-z]*c[A-Za-z]*$')
SPAWN_RE = re.compile(r'(?:spawn|spawnSync|execFile|execFileSync|execSync|exec|executablePath|Popen|run|call|check_call|'
                      r'check_output)\s*[:=(]\s*[\[(]?\s*["\'`](/Applications/[^"\'`\n]+)')


def prefix_pattern(space, extra=''):
    ws = '[%s]+' % space
    word = '[^%s]+' % space
    alternatives = ['[A-Za-z_][A-Za-z0-9_]*=("[^"]*"|\'[^\']*\'|[^%s"\'])*%s' % (space, ws)]
    for name, (letters, longs) in PREFIX_OPTIONS.items():
        options = []
        if letters:
            options.append('-[^%s%s-]*[%s]%s%s' % (letters, space, letters, ws, word))
        if longs:
            options.append('--(%s)%s%s' % ('|'.join(longs), ws, word))
        options.append('-p' if name == 'command' else '-[^%s]+' % space)
        positional = ('%s%s' % (ws, word)) * POSITIONAL.get(name, 0)
        alternatives.append('%s(%s(%s))*%s%s' % (name, ws, '|'.join(options), positional, ws))
    return '(%s%s)*' % (extra, '|'.join(alternatives))


FALLBACK_RE = re.compile(r'(?:^|[;&|(\n`]|\$\(|-[A-Za-z]*c\s+["\'])[ \t]*'
                         + prefix_pattern(' \\t', r'\d*&?[<>]+[&|]?[ \t]*[^ \t\n]+[ \t]+|')
                         + r'(?:["\'](/Applications/[^"\'\n]+)["\']|(/Applications/\S+)|((?:/usr/bin/)?(?:open|osascript))(?=[ \t]+[^(\s]|[ \t]*$))',
                         re.M)
PUNCTUATION = ';&|()<>\n'
HEREDOC_RE = re.compile(r'(?<!<)<<(?!<)(-?)[ \t]*([\'"]?)([A-Za-z0-9_.-]+)\2')
TARGET_RE = re.compile(r'[^,\[\]{}()"\'`]+')

SHIM_SCRIPT = '''#!/bin/sh
echo "autopilot host_guard: ${0##*/} is blocked; %s" >&2
exit 126
''' % ADVICE.replace('"', '\\"')

ZSH_COMMON = r'''typeset -g __hg_root=%(root)s
typeset -g __hg_user=${AUTOPILOT_HOST_GUARD_USER_ZDOTDIR:-$HOME}
typeset -gi __hg_armed=${__hg_armed:-0}
%(tables)s__hg_blocked() {
  emulate -L zsh
  local -a words
  local w u p rest c start=1 opts=0 need=0 split=0 pos=0 redir=0
  words=(${(z)1})
  for w in $words; do
    u=${(Q)w}
    if (( redir )); then
      redir=0
      continue
    fi
    case $u in
      (';'|'&&'|'||'|'|'|'|&'|'&'|'&|'|'&!'|'('|'{'|';;'|';&'|';|'|$'\n') start=1 opts=0 need=0 split=0 pos=0; continue ;;
    esac
    if [[ $u =~ '^[0-9]*&?[<>]+[&|]?-?$' ]]; then
      [[ $u == *- ]] || redir=1
      continue
    fi
    (( start )) || continue
    if (( need )); then
      need=0
      if (( split )); then
        split=0 start=0
        __hg_blocked "$u" && return 0
      fi
      continue
    fi
    if (( opts )) && [[ $u == -?* ]]; then
      if [[ $u == -- ]]; then
        opts=0
        continue
      fi
      if [[ $p == command && $u == -[vV] ]]; then
        start=0
        continue
      fi
      if [[ $u == --* ]]; then
        if [[ $u == --split-string=* && $p == env ]]; then
          start=0
          __hg_blocked "${u#*=}" && return 0
        elif [[ $u != *=* && " ${__hg_long[$p]} " == *" ${u#--} "* ]]; then
          need=1
          [[ $u == --split-string ]] && split=1
        fi
        continue
      fi
      rest=${u#-}
      while [[ -n $rest ]]; do
        c=${rest[1]}
        rest=${rest[2,-1]}
        if [[ -n ${__hg_opts[$p]} && ${__hg_opts[$p]} == *"$c"* ]]; then
          if [[ -n $rest ]]; then
            if [[ $p$c == envS ]]; then
              start=0
              __hg_blocked "$rest" && return 0
            fi
          else
            need=1
            [[ $p$c == envS ]] && split=1
          fi
          break
        fi
      done
      continue
    fi
    if (( pos )); then
      (( pos-- ))
      continue
    fi
    if [[ $u =~ '^[A-Za-z_][A-Za-z0-9_]*=' ]]; then
      continue
    fi
    case $u in
      (then|do|else|elif|if|while|until|'!'|'{'|'}'|'('|')') opts=0; continue ;;
    esac
    if (( ${+__hg_opts[$u]} )); then
      p=$u opts=1 pos=${__hg_pos[$u]:-0}
      continue
    fi
    if [[ $u == /Applications/* || $u == /usr/bin/open || $u == /usr/bin/osascript ]]; then
      REPLY=$u
      return 0
    fi
    start=0 opts=0
  done
  return 1
}
__hg_install() {
  setopt DEBUG_BEFORE_CMD
  TRAPDEBUG() {
    [[ :$PATH: == :$__hg_root/bin:* ]] || path=("$__hg_root/bin" ${path:#"$__hg_root/bin"})
    (( __hg_armed )) || return 0
    [[ $ZSH_DEBUG_CMD == */Applications/* || $ZSH_DEBUG_CMD == */usr/bin/o* ]] || return 0
    if __hg_blocked "$ZSH_DEBUG_CMD"; then
      print -u2 -r -- "autopilot host_guard: $REPLY is blocked; %(advice)s"
      setopt ERR_EXIT
      return 126
    fi
    return 0
  }
}
__hg_after() {
  if [[ ${ZDOTDIR:-$HOME} != $__hg_user ]]; then
    __hg_user="${ZDOTDIR:-$HOME}"
    export AUTOPILOT_HOST_GUARD_USER_ZDOTDIR="$__hg_user"
  fi
  export ZDOTDIR="$__hg_root/zsh"
  __hg_install
  [[ -o rcs ]] || __hg_armed=1
}
'''

ZSH_STAGE = '''%(common)sZDOTDIR="$__hg_user"
[[ -r $ZDOTDIR/%(name)s ]] && source "$ZDOTDIR/%(name)s"
__hg_after
%(arm)s
'''

ARM = {
    '.zshenv': '[[ -o login || -o interactive ]] || __hg_armed=1',
    '.zprofile': '',
    '.zshrc': '[[ -o login ]] || __hg_armed=1',
    '.zlogin': '__hg_armed=1',
}

BASH_ENV_SCRIPT = r'''if [ -n "${AUTOPILOT_HOST_GUARD_USER_BASH_ENV-}" ] && [ -r "$AUTOPILOT_HOST_GUARD_USER_BASH_ENV" ]; then
  . "$AUTOPILOT_HOST_GUARD_USER_BASH_ENV"
fi
__hg_root=%(root)s
case ":$PATH:" in
  ":$__hg_root/bin:"*) ;;
  *) PATH="$__hg_root/bin:$PATH"; export PATH ;;
esac
__hg_re=%(regex)s
__hg_debug() {
  if [[ $BASH_COMMAND =~ $__hg_re ]]; then
    echo "autopilot host_guard: $BASH_COMMAND is blocked; %(advice)s" >&2
    exit 126
  fi
  return 0
}
set -o functrace
trap '__hg_debug' DEBUG
'''


def write_if_changed(path: Path, text: str, mode: int) -> None:
    try:
        if path.read_text() == text and (path.stat().st_mode & 0o777) == mode:
            return
    except OSError:
        pass
    tmp = path.with_name('.%s.%d.tmp' % (path.name, os.getpid()))
    tmp.write_text(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def bash_regex():
    return ('^[[:space:]]*' + prefix_pattern('[:space:]') + '["\']?(/Applications/|/usr/bin/(%s)([[:space:]]|$))'
            % '|'.join(SHIMS))


def ansi_quote(text):
    return "$'" + text.replace('\\', '\\\\').replace("'", "\\'") + "'"


def zsh_tables():
    def assoc(name, values):
        return 'typeset -gA %s\n%s=(%s)\n' % (name, name, ' '.join('%s %s' % (k, shlex.quote(v)) for k, v in values))
    return (assoc('__hg_opts', [(k, v[0]) for k, v in PREFIX_OPTIONS.items()])
            + assoc('__hg_long', [(k, ' '.join(v[1])) for k, v in PREFIX_OPTIONS.items()])
            + assoc('__hg_pos', [(k, str(v)) for k, v in POSITIONAL.items()]))


def install(root) -> Path:
    root = Path(root).resolve()
    for sub in ('bin', 'zsh'):
        (root / sub).mkdir(parents=True, exist_ok=True)
    for name in SHIMS:
        write_if_changed(root / 'bin' / name, SHIM_SCRIPT, 0o755)
    advice = ADVICE.replace('"', '\\"').replace('%', '%%')
    common = ZSH_COMMON % {'root': shlex.quote(str(root)), 'advice': advice, 'tables': zsh_tables()}
    for name, arm in ARM.items():
        write_if_changed(root / 'zsh' / name, ZSH_STAGE % {'common': common, 'name': name, 'arm': arm}, 0o644)
    write_if_changed(root / 'bash_env', BASH_ENV_SCRIPT % {'root': shlex.quote(str(root)), 'advice': advice,
                                                           'regex': ansi_quote(bash_regex())}, 0o644)
    return root


def worker_env(env: dict, root) -> dict:
    root = Path(root)
    env = dict(env)
    shim = str(root / 'bin')
    rest = [p for p in env.get('PATH', '').split(os.pathsep) if p and p != shim]
    env['PATH'] = os.pathsep.join([shim] + rest)
    if env.get('ZDOTDIR') and 'AUTOPILOT_HOST_GUARD_USER_ZDOTDIR' not in env:
        env['AUTOPILOT_HOST_GUARD_USER_ZDOTDIR'] = env['ZDOTDIR']
    if env.get('BASH_ENV') and 'AUTOPILOT_HOST_GUARD_USER_BASH_ENV' not in env:
        env['AUTOPILOT_HOST_GUARD_USER_BASH_ENV'] = env['BASH_ENV']
    env['ZDOTDIR'] = str(root / 'zsh')
    env['BASH_ENV'] = str(root / 'bash_env')
    env['AUTOPILOT_HOST_GUARD'] = str(root)
    return env


def tokens(script: str):
    lex = shlex.shlex(script, posix=True, punctuation_chars=PUNCTUATION)
    lex.whitespace = ' \t\r'
    lex.whitespace_split = True
    lex.commenters = ''
    return list(lex)


def is_separator(token: str) -> bool:
    return token != ')' and bool(token) and all(c in ';&|()\n' for c in token)


def is_redirect(token: str) -> bool:
    return bool(token) and all(c in PUNCTUATION for c in token) and ('<' in token or '>' in token)


def resolve(words):
    prefix, opts, need, split, positional, skip = None, False, False, False, 0, False
    for i, word in enumerate(words):
        following = words[i + 1] if i + 1 < len(words) else ''
        if skip:
            skip = False
            continue
        if is_redirect(word):
            skip = not word.endswith('&') or word in ('>&', '<&')
            continue
        if word.isdigit() and is_redirect(following):
            continue
        if need:
            need = False
            if split:
                return 'split', word
            continue
        if opts and word.startswith('-') and word != '-':
            if word == '--':
                opts = False
            elif prefix == 'command' and word in ('-v', '-V'):
                return None
            elif word.startswith('--'):
                name, eq, value = word[2:].partition('=')
                if prefix == 'env' and name == 'split-string' and eq:
                    return 'split', value
                if not eq and name in PREFIX_OPTIONS[prefix][1]:
                    need, split = True, prefix == 'env' and name == 'split-string'
            else:
                letters = PREFIX_OPTIONS[prefix][0]
                for k, c in enumerate(word[1:]):
                    if c in letters:
                        rest = word[k + 2:]
                        if not rest:
                            need, split = True, prefix + c == 'envS'
                        elif prefix + c == 'envS':
                            return 'split', rest
                        break
            continue
        if positional:
            positional -= 1
            continue
        if ASSIGNMENT_RE.match(word):
            continue
        if word in KEYWORDS:
            opts = False
            continue
        if word in PREFIX_OPTIONS:
            prefix, opts, positional = word, True, POSITIONAL.get(word, 0)
            continue
        return 'word', i
    return None


def simple_commands(words):
    start = 0
    for i, word in enumerate(words + [';']):
        if is_separator(word):
            yield start, words[start:i]
            start = i + 1


def consumer(text: str, depth: int = 0) -> str:
    try:
        words = tokens(text)
    except ValueError:
        words = text.split()
    found = resolve(words)
    if not found:
        return ''
    if found[0] == 'split':
        return consumer(found[1], depth + 1) if depth < 4 else ''
    return words[found[1]].rsplit('/', 1)[-1]


def heredoc_starts(line: str, quote: str):
    found, segments, i, segment = [], [], 0, 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == quote:
                quote = ''
            elif c == '\\' and quote == '"':
                i += 1
        elif c in '\'"':
            quote = c
        elif c == '\\':
            i += 1
        elif c == '#' and (i == 0 or line[i - 1] in ' \t;&|('):
            break
        elif c in ';&|(`' and not (c == '&' and (line[i - 1:i] in ('<', '>') or line[i + 1:i + 2] == '>')) \
                and not (c == '|' and line[i - 1:i] == '>'):
            sep = line[i:i + 2] if line[i:i + 2] in ('||', '&&', '|&', ';;', ';&') else c
            segments.append((line[segment:i], sep in ('|', '|&')))
            i += len(sep)
            segment = i
            continue
        elif line.startswith('<<', i) and not line.startswith('<<<', i):
            m = HEREDOC_RE.match(line, i)
            if m:
                found.append((bool(m.group(1)), m.group(3), len(segments)))
                i = m.end()
                continue
        i += 1
    segments.append((line[segment:i], False))
    starts = []
    for strip_tabs, delimiter, index in found:
        to_shell = False
        for text, piped in segments[index:]:
            if consumer(text) in SHELLS:
                to_shell = True
                break
            if not piped:
                break
        starts.append((strip_tabs, delimiter, to_shell))
    return starts, quote


def split_heredocs(script: str):
    if '<<' not in script:
        return script, []
    kept, bodies, pending, quote = [], [], [], ''
    for line in script.split('\n'):
        if pending:
            strip_tabs, delimiter, to_shell, body = pending[0]
            if (line.lstrip('\t') if strip_tabs else line) == delimiter:
                pending.pop(0)
                if to_shell:
                    bodies.append('\n'.join(body))
            else:
                body.append(line)
            continue
        kept.append(line)
        found, quote = heredoc_starts(line, quote)
        pending = [(strip_tabs, delimiter, to_shell, []) for strip_tabs, delimiter, to_shell in found]
    return '\n'.join(kept), bodies


def launches(script: str, depth: int = 0):
    original = script
    script, bodies = split_heredocs(script)
    if depth < 4:
        nested = [hit for body in bodies for hit in launches(body, depth + 1)]
    else:
        nested = []
    try:
        words = tokens(script)
    except ValueError:
        return nested + fallback_launches(script, original if depth == 0 else '')
    hits = nested
    for offset, command in simple_commands(words):
        found = resolve(command)
        if not found:
            continue
        if found[0] == 'split':
            if depth < 4:
                hits.extend(launches(found[1], depth + 1))
            continue
        i = found[1]
        word = command[i]
        following = words[offset + i + 1] if offset + i + 1 < len(words) else ''
        name = word.rsplit('/', 1)[-1]
        if word.startswith('/Applications/'):
            hits.append(word)
        elif name in SHIMS and word in (name, '/usr/bin/' + name) and not following.startswith(('(', ')')):
            hits.append(word)
        elif name in SHELLS and depth < 4:
            for j in range(i + 1, len(command) - 1):
                if SHELL_C_RE.match(command[j]):
                    hits.extend(launches(command[j + 1], depth + 1))
                    break
    if depth == 0:
        hits.extend(m.group(1) for m in SPAWN_RE.finditer(original))
    return hits


def fallback_launches(script: str, spawn_text: str = ''):
    hits = [next(g for g in m.groups()[-3:] if g) for m in FALLBACK_RE.finditer(script)]
    return hits + [m.group(1) for m in SPAWN_RE.finditer(spawn_text)]


def json_events(text: str):
    text = text.strip()
    if not text:
        return []
    try:
        doc = json.loads(text)
        return doc if isinstance(doc, list) else [doc]
    except ValueError:
        pass
    events = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(('{', '[')):
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            events.extend(doc if isinstance(doc, list) else [doc])
    return events


def transcript_commands(text: str):
    commands, stack = [], list(reversed(json_events(text)))
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            if node.get('type') == 'command_execution' and isinstance(node.get('command'), str):
                commands.append(node['command'])
            elif (node.get('type') == 'tool_use' and node.get('name') == 'Bash'
                  and isinstance(node.get('input'), dict) and isinstance(node['input'].get('command'), str)):
                commands.append(node['input']['command'])
            stack.extend(reversed(list(node.values())))
    return list(dict.fromkeys(commands))


def scan_transcript(stdout: str, stderr: str = ''):
    found = {}
    for command in transcript_commands(stdout) + transcript_commands(stderr):
        for hit in launches(command):
            match = TARGET_RE.match(hit)
            found.setdefault(match.group(0).strip() if match else hit, command)
    return [{'target': target, 'command': command} for target, command in found.items()]
