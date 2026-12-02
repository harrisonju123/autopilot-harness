# Autopilot Claude entry point

Read AGENTS.md, docs/PRODUCT.md and docs/OPERATIONS.md. These are the same rules Codex uses.

No code comments or explanatory docstrings. No E2E tests or E2E frameworks. Keep only focused tests that catch meaningful failures.

Workers run under the self-hosting supervisor, which owns git and dispatch. Do not spawn nested model sessions. Return the assigned structured result after completing or honestly blocking the task.
