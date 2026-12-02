# Changelog

## 0.6.0

- Add revisioned workflow state and task-specific bounded context packages.
- Persist logical subtask IDs, Codex session IDs, structured results, and continuation summaries.
- Resume only the same workflow/logical task in the same project and sandbox; fall back only for definite missing-session errors.
- Compact long-running logical work into a fresh session with a saved result summary.
- Add a configurable 2,000–40,000 character context budget (default 12,000).
- Preserve the existing detached worker queue, batch entry points, SQLite store, and concurrency controls.

## 0.6.2

- Restore the global model and reasoning controls to the visible sidebar settings; show the active local Codex default when no plugin override is set.
- Preserve existing model/effort preferences when saving only other settings.
- Replace the free-form context size with 128K, 256K, 512K, and 1M character presets (256K default); normalize legacy values safely.

## 0.7.0

- Add Dispatch Fencing (`active_dispatch_id`) on workflow subtasks so stale workers from superseded retries cannot overwrite newer dispatch results or summaries.
- Add Delta Context Handoff (`synced_workflow_revision` and synced fact/decision/file cursors) when resuming the same native Codex session (`codex exec resume`), preserving prompt cache and session file memory while automatically falling back to full context on missing-session recovery or retry.
- Add Transactional Outbox recovery in `reconcile()` to relaunch orphaned `queued` tasks without a registered worker PID after a 15-second grace period (up to 3 attempts) instead of waiting 1 hour.
- Surface subtask `unresolved` items directly in `codex_batch_status` and sidebar batch notices.
- Redesign the sidebar UI (`app/history.html`) with polished light/dark theme tokens, status badges, animated live-activity indicators, compact collapsible settings dock, backend-driven global status counts & filtering (`status_filter`), quick inline retry for failed tasks, improved conversation readability, and upgraded context menus/dialogs.
