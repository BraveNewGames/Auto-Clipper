# Orchestrator Project Settings — Auto-Clipper

Project Settings are the source of truth for agent and model defaults. The owner chooses the worker, orchestrator and reviewer harnesses, models and effort levels there; workers currently use Codex. Do not hard-code a Claude-only setup or replace the whole project config.

## Rules and review

- Worker rules: `.orchestrator/worker-rules.md`.
- Orchestrator rules: `.orchestrator/orchestrator-rules.md`.
- Independent review remains required before merging production-intended and risky-area changes, even when automatic review is off. Use an Opus reviewer for risky-area changes: time-coordinate, synchronization or coverage mapping; import/export formats; transcription metadata or schema; privacy; file deletion or overwrite; project settings; and release code.
- Other per-task model overrides are owner choices. Existing sessions may retain older rules; new sessions use the current project settings and rules.

Approval settings for agent tools do not replace the owner's scope, merge or release gates.
