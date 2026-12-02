import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('autopilot_hostguard_test', Path(__file__).resolve().parents[1] / 'harness/hostguard.py')
hostguard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hostguard)

CHROME_PROBE = '/Applications/Google Chrome.app/Contents/MacOS/Autopilot Guard Probe'
F003_EVENT = {'type': 'item.completed', 'item': {
    'id': 'item_15', 'type': 'command_execution',
    'command': "/bin/zsh -lc \"'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' --headless=new --disable-gpu "
               "--no-first-run --no-default-browser-check --remote-debugging-port=9286 "
               "--user-data-dir=/tmp/f003-review.hgunqD/chrome-profile about:blank\"",
    'aggregated_output': '', 'exit_code': 134, 'status': 'failed'}}


def codex_command(command):
    return json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution', 'command': command,
                                                          'aggregated_output': '', 'exit_code': 0}})


class HostGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hostguard-unit-')
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.guard = hostguard.install(self.root / 'Application Support' / 'hostguard')

    def tearDown(self):
        self.tmp.cleanup()

    def run_shell(self, argv, path='/usr/bin:/bin:/usr/sbin:/sbin'):
        env = hostguard.worker_env({'HOME': str(self.home), 'PATH': path, 'USER': os.environ.get('USER', 'unit')}, self.guard)
        return subprocess.run(argv, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_install_writes_shims_and_shell_hooks_idempotently(self):
        for name in ('open', 'osascript'):
            self.assertTrue(os.access(self.guard / 'bin' / name, os.X_OK))
        for name in ('.zshenv', '.zprofile', '.zshrc', '.zlogin'):
            self.assertIn('__hg_root=', (self.guard / 'zsh' / name).read_text())
        before = (self.guard / 'bin' / 'open').stat().st_mtime_ns
        self.assertEqual(hostguard.install(self.guard), self.guard)
        self.assertEqual((self.guard / 'bin' / 'open').stat().st_mtime_ns, before)
        env = hostguard.worker_env({'PATH': '/usr/bin:/bin', 'ZDOTDIR': '/custom/zdot', 'BASH_ENV': '/custom/env'}, self.guard)
        self.assertEqual(env['PATH'].split(':')[0], str(self.guard / 'bin'))
        self.assertEqual(env['ZDOTDIR'], str(self.guard / 'zsh'))
        self.assertEqual(env['AUTOPILOT_HOST_GUARD_USER_ZDOTDIR'], '/custom/zdot')
        self.assertEqual(env['AUTOPILOT_HOST_GUARD_USER_BASH_ENV'], '/custom/env')

    def test_login_zsh_keeps_the_shim_first_after_path_helper_and_user_profiles(self):
        (self.home / '.zshenv').write_text('setopt SH_WORD_SPLIT\nexport FROM_ZSHENV=1\n')
        (self.home / '.zprofile').write_text('typeset -U path\npath=(/usr/bin $path)\n/Applications/NoSuch.app/Contents/MacOS/x 2>/dev/null\n')
        p = self.run_shell(['/bin/zsh', '-lc', 'echo $FROM_ZSHENV; command -v open; command -v osascript; false; echo $?'])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.splitlines(), ['1', str(self.guard / 'bin' / 'open'), str(self.guard / 'bin' / 'osascript'), '1'])

    def test_shim_refuses_open_with_headless_shell_advice(self):
        p = self.run_shell(['/bin/zsh', '-c', 'open -a "Google Chrome"; echo rc=$?'], path='/bin')
        self.assertEqual(p.stdout.strip(), 'rc=126')
        self.assertIn('open is blocked', p.stderr)
        self.assertIn('chrome-headless-shell', p.stderr)

    def test_direct_applications_execution_is_refused_in_zsh_and_bash(self):
        for argv in (['/bin/zsh', '-lc', "'%s' --headless=new; echo ran" % CHROME_PROBE],
                     ['/bin/zsh', '-c', 'mkdir -p "%s/m" && "%s" --version' % (self.root, CHROME_PROBE)],
                     ['/bin/zsh', '-lc', "(cd /tmp && env FOO=1 '%s')" % CHROME_PROBE],
                     ['/bin/bash', '-c', "'%s' --headless; echo ran" % CHROME_PROBE]):
            with self.subTest(argv=argv):
                p = self.run_shell(argv)
                self.assertEqual(p.returncode, 126, p.stderr)
                self.assertNotIn('ran', p.stdout)
                self.assertIn('is blocked', p.stderr)
                self.assertIn('chrome-headless-shell', p.stderr)
        p = self.run_shell(['/bin/zsh', '-lc', "ls '/Applications' >/dev/null; echo listed; /usr/bin/true && echo ok"])
        self.assertEqual((p.returncode, p.stdout.split()), (0, ['listed', 'ok']), p.stderr)

    def test_prefix_option_arguments_redirections_and_absolute_open_are_refused(self):
        probe = "'/Applications/Autopilot Review Nonexistent.app/Contents/MacOS/probe'"
        blocked = ['env -u DISPLAY ' + probe, 'env -iu DISPLAY ' + probe, 'env --unset DISPLAY ' + probe,
                   'nice -n 5 ' + probe, 'exec -a name ' + probe, '2>/dev/null ' + probe,
                   "2>/dev/null /usr/bin/open -a 'Google Chrome'", '/usr/bin/osascript -e 1']
        allowed = ['env -u DISPLAY /usr/bin/true', 'env -i ls %s 2>/dev/null; true' % probe, 'command -v %s; true' % probe]
        for shell in ('/bin/zsh', '/bin/bash'):
            for command in blocked + allowed:
                with self.subTest(shell=shell, command=command):
                    p = self.run_shell([shell, '-c', command + '; echo ran'])
                    if command in blocked:
                        self.assertEqual(p.returncode, 126, p.stderr)
                        self.assertNotIn('ran', p.stdout)
                        self.assertIn('chrome-headless-shell', p.stderr)
                    else:
                        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'ran'), p.stderr)
        for command in blocked:
            with self.subTest(scan=command):
                self.assertTrue(hostguard.scan_transcript(codex_command('/bin/zsh -lc %s' % json.dumps(command))))
        self.assertEqual(hostguard.scan_transcript('\n'.join(codex_command(c) for c in allowed)), [])

    def test_scan_reads_heredocs_fed_to_shells_only(self):
        self.assertEqual(hostguard.launches("bash <<'EOF'\nenv -u D /Applications/X.app/x\nEOF"), ['/Applications/X.app/x'])
        self.assertEqual(hostguard.launches("node <<'JS'\nopen(1); it's\nJS\nopen -a Safari"), ['open'])
        body = "\n'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' --headless\nEOF"
        for head in ("env sh <<'EOF'", "command sh <<'EOF'", '"/bin/bash" <<EOF', 'env -u D bash <<EOF',
                     'sudo -u root sh <<EOF', 'timeout 5 zsh <<EOF', '2>/dev/null bash <<EOF',
                     "env -S 'sh -x' <<EOF", "cat <<'EOF' 2>&1 | env bash -s", 'x=$(nice -n 5 sh <<EOF'):
            with self.subTest(head=head):
                self.assertEqual(hostguard.launches(head + body),
                                 ['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'])
        for head in ('cat > notes.md <<EOF', 'env python3 <<EOF', 'command -v sh <<EOF', 'cat <<EOF && sh x'):
            with self.subTest(head=head):
                self.assertEqual(hostguard.launches(head + '\nopen the docs\nEOF'), [])
        self.assertEqual(hostguard.launches('(cd /tmp); open dist/index.html'), ['open'])

    def test_scan_flags_the_recorded_f003_chrome_launch(self):
        stdout = '\n'.join([json.dumps({'type': 'thread.started'}), json.dumps(F003_EVENT),
                            json.dumps(dict(F003_EVENT, type='item.started'))])
        hits = hostguard.scan_transcript(stdout, '')
        self.assertEqual([h['target'] for h in hits], ['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'])
        self.assertEqual(hits[0]['command'], F003_EVENT['item']['command'])

    def test_scan_flags_open_in_claude_transcripts_and_ignores_inspection(self):
        events = [{'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'npm run build && open dist/index.html'}}]}}]
        self.assertEqual([h['target'] for h in hostguard.scan_transcript(json.dumps(events))], ['open'])
        benign = [
            "/bin/zsh -lc \"ls '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'; command -v node\"",
            "/bin/zsh -lc \"python3 - <<'EOF'\nopen(p,'w').write(s)\nEOF\"",
            'for m in old open; do case $m in\nopen) echo x;;\nesac; done',
            'command -v open; which osascript; ls /Applications | grep -i chrome',
            '/usr/bin/python3 -c "print(1)"',
        ]
        self.assertEqual(hostguard.scan_transcript('\n'.join(codex_command(c) for c in benign)), [])


if __name__ == '__main__':
    unittest.main()
