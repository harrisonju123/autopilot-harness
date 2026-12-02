# Autopilot agent rules

This repository is the harness that supervises autonomous development. Live supervisors for other projects run released copies of it, so a defect here can stall or damage real work. Optimize for correctness and recoverability over features.

Code rules: no code comments or explanatory docstrings; no end-to-end tests or E2E frameworks. Keep focused tests only when they catch a meaningful failure, and delete redundant or obsolete tests. Clear names; rationale goes in docs.

- Python standard library only. No new runtime dependencies.
- Supported interpreter: `python3` on PATH (Homebrew 3.13; 3.11+ required). macOS `/usr/bin/python3` is 3.9 and unsupported: do not run checks with it and do not report its results as failed checks.
- Never weaken a gate: exact-SHA review, ownership and protected paths, required checks, billing scrubbing, release gating, replay. A change that alters job classification must say so in its summary; the release gate will surface it.
- Fail closed. Uncertain state blocks only the affected task and preserves evidence; never delete worktrees, branches or job directories to make progress.
- Live jobs survive supervisor restarts. Do not add code that kills or orphans running workers except the existing timeout path.
- State schema changes need a forward migration that works on the existing SQLite files under `~/Library/Application Support/`; never require resetting state.
- Tests use temporary directories and fake CLIs. Never touch real state directories, LaunchAgents, `~/.local`, the operator's browsers or apps, or the network from tests.
- Before finishing, also run the replay against the first project's recorded jobs, read-only:
  `python3 harness/replay.py --config ~/game-project/autopilot/config.json`
  It must report 0 crashes. Report any differences and whether they are intended.
- Follow the user's global worktree, simulator and browser lifecycle rules. Never launch `/Applications` apps or `open`; use `chrome-headless-shell` with a throwaway profile if a browser is ever needed. Inside the Codex sandbox use `--remote-debugging-pipe`; ports cannot be bound there.
- Never promote a release, edit LaunchAgents, or restart supervisors. Promotion is an operator action.
