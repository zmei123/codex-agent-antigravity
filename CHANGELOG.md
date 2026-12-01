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
