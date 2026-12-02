import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

HARNESS = Path(__file__).absolute().parent


def definition(config_path):
    config_path = config_path.resolve()
    config = json.loads(config_path.read_text())
    repo = Path(config["repo"]).resolve()
    state = Path(config["state_dir"]).expanduser().resolve()
    worktrees = Path(config["worktree_root"]).expanduser().resolve()
    if worktrees == config_path.parent or worktrees in config_path.parents:
        raise SystemExit("Start the persistent service with the primary checkout's config, not a task worktree config.")
    label = config["service_label"]
    paths = [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return label, {
        "Label": label,
        "ProgramArguments": [sys.executable, str(HARNESS / "continuous.py"), "--config", str(config_path), "run"],
        "WorkingDirectory": str(repo),
        "EnvironmentVariables": {"PATH": os.pathsep.join(paths)},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 60,
        "ProcessType": "Interactive",
        "StandardOutPath": str(state / "supervisor.stdout.log"),
        "StandardErrorPath": str(state / "supervisor.stderr.log"),
    }, state


def main():
    parser = argparse.ArgumentParser(description="Install or inspect a project's supervisor LaunchAgent")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("command", choices=["start", "status", "definition"])
    parser.add_argument("--replace", action="store_true", help="replace a differing existing definition (live jobs keep running)")
    args = parser.parse_args()
    label, spec, state = definition(args.config)
    domain = "gui/{}".format(os.getuid())
    service = "{}/{}".format(domain, label)
    if args.command == "definition":
        sys.stdout.buffer.write(plistlib.dumps(spec))
        return 0
    loaded = subprocess.run(["launchctl", "print", service], capture_output=True, text=True)
    if args.command == "status":
        if loaded.returncode:
            print("Supervisor service {} is not loaded.".format(label))
            return 1
        for line in loaded.stdout.splitlines():
            if any(line.strip().startswith(key) for key in ("state =", "pid =", "last exit code =", "runs =")):
                print(line.strip())
        return 0
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    payload = plistlib.dumps(spec)
    same = plist.exists() and plist.read_bytes() == payload
    if loaded.returncode == 0 and same:
        print("Supervisor {} is already loaded; no duplicate started.".format(label))
        return 0
    if plist.exists() and not same and not args.replace:
        parser.error("An existing service definition differs; rerun with --replace to switch it.")
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o700)
    runner = HARNESS / "autopilot.py"
    config = str(args.config.resolve())
    commands = ["doctor"] if (state / "autopilot.sqlite3").exists() else ["doctor", "init"]
    for command in commands:
        result = subprocess.run([sys.executable, str(runner), "--config", config, command], cwd=spec["WorkingDirectory"])
        if result.returncode:
            print("{} failed; service was not changed.".format(command), file=sys.stderr)
            return result.returncode
    plist.parent.mkdir(parents=True, exist_ok=True)
    if loaded.returncode == 0:
        subprocess.run(["launchctl", "bootout", service], capture_output=True)
    plist.write_bytes(payload)
    plist.chmod(0o600)
    for delay in (0, 2, 5, 10):
        time.sleep(delay)
        result = subprocess.run(["launchctl", "bootstrap", domain, str(plist)])
        if result.returncode == 0:
            break
    if result.returncode:
        print("launchd bootstrap failed; saved definition preserved at {}".format(plist), file=sys.stderr)
        return result.returncode
    print("Supervisor {} started. Logs: {}".format(label, state))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
