# Autopilot product direction

Goal: a harness that turns a repository plus a written product direction into continuous, reviewed, merged progress with minimal operator attention, and tells the operator exactly when and why it needs them.

## Principles

- Subscription CLIs only; never paid API fallback.
- Every merge is reviewed by a different provider at the exact commit.
- Deterministic code supervises; models only build, review and plan.
- Recoverable by default: restarts, sleep, crashes and rate limits lose no work.
- The operator's machine and apps are off limits to workers.
- The harness improves itself through the same queue, but only the operator promotes a release.

## Near-term outcomes

1. Self-recovery: blocked work is retried differently before asking a human; identical repeated failures are flagged as harness bugs, not retried.
2. Outcome steering: planners aim milestones at stated product goals with something visible or playable, and never overlap live task ownership.
3. Isolation and capacity: workers cannot launch host apps; concurrency adapts to rate limits across all supervisors on the machine.
4. Accurate monitoring: alerts reflect spare capacity; stale bases are refreshed before rebuilds; playable builds trigger a playtest request.
5. Product shape: a status dashboard across projects, a one-command install for a new repo, and opt-in shared lessons.
