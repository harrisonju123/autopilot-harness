import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tomllib


HARNESS = Path(__file__).absolute().parent
WORKER_DOCS = ['AGENTS.md', 'CLAUDE.md', 'docs/PRODUCT.md', 'docs/OPERATIONS.md', 'docs/RUNNER-LIMITATIONS.md']


def detect_checks(repo):
    checks = []
    warnings = []
    test_dirs = [name for name in ('tests', 'test')
                 if (repo / name).is_dir() and any((repo / name).rglob('test*.py'))]
    test_files = list(repo.glob('test*.py'))
    for name in test_dirs:
        test_files.extend((repo / name).rglob('test*.py'))
    pyproject = repo / 'pyproject.toml'
    metadata = tomllib.loads(pyproject.read_text()) if pyproject.is_file() else {}
    pytest = ((repo / 'pytest.ini').is_file() or (repo / 'conftest.py').is_file()
              or 'pytest' in metadata.get('tool', {})
              or any((repo / name / 'conftest.py').is_file() for name in test_dirs))
    setup = repo / 'setup.cfg'
    if setup.is_file() and re.search(r'^\[tool:pytest\]\s*$', setup.read_text(), re.MULTILINE):
        pytest = True
    if not pytest:
        pytest = any(re.search(r'^(?:import pytest\b|from pytest\b|(?:async )?def test_)',
                               path.read_text(), re.MULTILINE) for path in test_files)
    if pytest:
        checks.append(['python3', '-m', 'pytest'])
    else:
        for name in test_dirs:
            checks.append(['python3', '-m', 'unittest', 'discover', '-s', name, '-v'])
        if any(repo.glob('test*.py')):
            checks.append(['python3', '-m', 'unittest', 'discover', '-s', '.', '-v'])
    game_check = None
    package = repo / 'package.json'
    if package.is_file():
        metadata = json.loads(package.read_text())
        if not isinstance(metadata, dict) or not isinstance(metadata.get('scripts', {}), dict):
            raise ValueError('package.json must contain an object with a scripts object')
        scripts = metadata.get('scripts', {})
        script = next((name for name in ('check', 'test', 'lint', 'build')
                       if isinstance(scripts.get(name), str) and scripts[name].strip()), None)
        game_check = ['npm', 'run', script or 'check']
        if script is None:
            warnings.append('Add a package.json check script before dispatch; npm run check is required.')
    if not checks and not game_check:
        warnings.append('No checks detected. Configure checks before dispatching work.')
    return checks, game_check, warnings


def executable(name):
    return shutil.which(name) or str(Path.home() / '.local' / 'bin' / name)


def starter_config(repo, github):
    project = re.sub(r'[^a-z0-9]+', '-', repo.name.lower()).strip('-')
    if not project:
        raise ValueError('repository name must contain a letter or digit')
    checks, game_check, warnings = detect_checks(repo)
    docs = [name for name in WORKER_DOCS if (repo / name).is_file()]
    config = {
        'project': project,
        'display_name': repo.name,
        'repo': str(repo),
        'github_repo': github,
        'base_branch': 'main',
        'worktree_root': str(repo.parent / (project + '-worktrees')),
        'state_dir': str(Path.home() / 'Library' / 'Application Support' / 'Autopilot' / project),
        'guard': executable('worktree-guard'),
        'providers': {name: {'executable': executable(name)} for name in ('codex', 'claude')},
        'billing': 'subscription-login-only',
        'api_fallback': False,
        'service_label': 'com.autopilot.' + project,
        'heartbeat_label': 'com.autopilot.' + project + '.heartbeat',
        'worker_docs': docs,
        'checks': checks,
        'game_check': game_check,
        'protected_paths': ['autopilot/', *docs],
    }
    return config, warnings


def onboard(repo, github):
    repo = repo.expanduser().resolve(strict=True)
    if not repo.is_dir() or not (repo / '.git').exists():
        raise ValueError('--repo must name the root of an existing Git checkout')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+', github) or github.split('/')[1] in ('.', '..'):
        raise ValueError('--github must be OWNER/NAME')
    folder = repo / 'autopilot'
    if folder.is_symlink():
        raise ValueError('refusing to write through a symlink: %s' % folder)
    config_path = folder / 'config.json'
    tasks_path = folder / 'tasks.json'
    for path in (config_path, tasks_path):
        if os.path.lexists(path):
            raise FileExistsError('refusing to overwrite %s' % path)
    config, warnings = starter_config(repo, github)
    state = Path(config['state_dir'])
    if (state / 'autopilot.sqlite3').exists():
        raise ValueError('state already initialized at %s; choose distinct paths and labels manually' % state)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.mkdir(exist_ok=True)
    for path, value in ((tasks_path, []), (config_path, config)):
        with path.open('x') as stream:
            stream.write(json.dumps(value, indent=2) + '\n')
    print('Created %s and %s.' % (config_path, tasks_path), flush=True)
    print('Add bounded tasks to tasks.json and review the detected checks and base_branch (main).', flush=True)
    print('The empty starter queue will fail doctor until tasks are added.', flush=True)
    for warning in warnings:
        print(warning, flush=True)
    doctor = [sys.executable, str(HARNESS / 'autopilot.py'), '--config', str(config_path), 'doctor']
    print('$ ' + shlex.join(doctor), flush=True)
    try:
        result = subprocess.run(doctor, cwd=repo, timeout=600).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        print('doctor could not finish: %s' % exc, file=sys.stderr)
        result = 1
    print('Doctor %s. Files retained; resolve failures and rerun doctor before installing services.'
          % ('passed' if result == 0 else 'failed'), flush=True)
    print('Run these commands when ready; onboarding has not installed or started any services:', flush=True)
    for script, command in (('local_service.py', 'start'), ('heartbeat.py', 'install')):
        print(shlex.join([sys.executable, str(HARNESS / script), '--config', str(config_path), command]), flush=True)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='Write starter Autopilot files and run doctor without starting services')
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--github', required=True, metavar='OWNER/NAME')
    args = parser.parse_args(argv)
    try:
        return onboard(args.repo, args.github)
    except (OSError, ValueError) as exc:
        print('onboard: %s' % exc, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
