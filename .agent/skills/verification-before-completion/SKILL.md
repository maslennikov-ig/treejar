---
name: verification-before-completion
description: "Use when about to claim a cohesive task, fix, build, test result, or release is complete or passing."
---

# Current Harness verification-before-completion

Read `~/.agents/skills/superpowers/verification-before-completion/SKILL.md` and apply its current
instructions for this task. Resolve its supporting references from that
global skill directory. The project's `AGENTS.md` and current authorization
control project boundaries; legacy copies are not another contract.

## Treejar Pre-Push Reminders

- When changing a runtime default or guard (e.g., fail-closed `bot_enabled`), `git grep` all test callers of affected entrypoints (`process_incoming_batch`, `_process_batch_inner`, etc.) before pushing.
- Before committing `.codex/handoff.md`, verify it preserves all tokens required by `scripts/orchestration/run_process_verification.sh` (`## Next recommended`, `Next stage id:`, `Recommended action:`, `## Starter prompt for next orchestrator`, `Use $orchestrator-stage`, `## Explicit defers`) and repin `.codex/stages/tj-ee5f/traceability-manifest.json`.
- When checking OpenRouter funding, always query both `/api/v1/credits` (prepaid balance) and `/api/v1/key` (key limit).
