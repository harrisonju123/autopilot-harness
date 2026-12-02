# Autopilot

A local, subscription-only supervisor that builds software autonomously with Codex and Claude CLI workers: a task queue, isolated worktrees, independent cross-provider review of exact commits, private PR integration, health monitoring, and a daily digest. The harness is also developed by its own supervisor, and changes reach live supervisors only through gated releases (`harness/release.py`).

- Operating guide: docs/OPERATIONS.md
- Product direction: docs/PRODUCT.md
- Known boundaries: docs/RUNNER-LIMITATIONS.md

Python 3.11+ standard library only. macOS (launchd, `osascript` notifications).

## Requirements

- `codex` and/or `claude` CLIs signed in with a subscription; API-key billing is refused.
- `gh` authenticated with push and merge access to the target repository.
- A worktree guard executable (config key `guard`) implementing `create`, `register`, `finish`, `run` and `status` as described in docs/OPERATIONS.md. It is not included here.

## Security model

- Workers and project checks execute model-written code as your user, with your `gh` credentials, SSH keys and home directory reachable. Claude jobs are sandboxed only when `private_data` is configured; project checks and `npm ci` lifecycle scripts are not sandboxed. Run it on a machine and account you are prepared to expose to that code.
- Integration refuses to push unless the target GitHub repository is private, and ops publication refuses a non-private self-host repository. Pull requests from forks are ignored.
- A candidate whose diff adds a configured worker secret value is blocked before push.
- The dashboard binds to 127.0.0.1 and rejects requests whose `Host` header is not local.

## Start

```sh
AUTOPILOT="$HOME/Library/Application Support/Autopilot/current"
python3 "$AUTOPILOT/harness/onboard.py" --repo /path/to/repo --github OWNER/NAME
```

This creates starter config and task files without overwriting existing files, runs doctor, and prints service install commands. It never installs or starts services. Add the first tasks and review the detected checks before starting; the empty starter queue initially fails doctor. See [onboarding](docs/OPERATIONS.md#onboard-a-repository) for the defaults and task format.

```sh
python3 -m unittest discover -s tests
```
