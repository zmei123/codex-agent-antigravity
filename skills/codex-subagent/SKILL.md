---
name: codex-subagent
description: Delegate user-requested coding, investigation, independent parallel work, or read-only code review to the local Codex CLI.
---

# Codex sub-agent delegation

Codex is an external peer launched through local `codex exec`, not an Antigravity-native agent or replacement primary model. Detached workers persist independently of the MCP control process. The parent agent selects and scopes tasks, verifies results, and reports completion.

## Tools

- `codex_run(prompt, title?, cwd?, model?, reasoning_effort?, sandbox?, allow_write?, timeout_seconds?, session_id?, fork?)`: submit one task and get a task ID.
- `codex_run_batch(tasks, max_parallel?)`: atomically submit 1–8 independent subtasks. Each task has a self-contained prompt and optional title, cwd, model, effort, timeout. Returns a batch ID and each task ID.
- `codex_review(cwd, base?, model?, reasoning_effort?, timeout_seconds?)`: read-only Git review of uncommitted changes or a diff against a base ref. The installed Codex CLI does not accept a custom focus prompt together with review-scope flags.
- `codex_task_status(task_id)` / `codex_cancel_task(task_id)` / `codex_retry_task(task_id)`: inspect, cancel, or explicitly create a new attempt for a failed/interrupted/blocked delegated task; no automatic retries.
- `codex_batch_status(batch_id, include_results?)`: get per-status batch counts, all task IDs, and optional bounded results in one call.
- `codex_diagnose(cwd?)`: inspect local CLI/login signals, project readability, DB health, queue depth and concurrency without a model request.
- `codex_cleanup_preview(task_id)`: preview cleanup candidates. In the Codex panel, removal requires explicit confirmation. Never force-remove or automatically clean a worktree.
- `codex_list_models()` / `codex_history(session_id?, query?)` / `codex_read_session(session_id)`.

## Dispatch policy

1. Delegate only when the user asks to use Codex. Default to one task. Batch only genuinely independent subtasks; sequence dependent work rather than manufacturing parallelism.
2. The user configures the global concurrency limit (1–8; default 4). A batch can use a lower per-batch limit. The persistent queue is capped at 20 active/queued tasks.
3. Workers do not message each other; a batch is independent parallel work, not an agent team. Parent explicitly passes verified results between sequential tasks.
4. Omit model/effort to use the saved global default in Codex → 全局子代理默认值; if none is saved, fall back to local Codex config. A per-task override remains possible.
5. Default read-only. Explicitly authorized edits require both `sandbox: "workspace-write"` and `allow_write: true`; each worker gets a detached worktree from committed `HEAD`, excludes uncommitted files, and never auto-merges.
6. Prefer `codex_review` for scoped read-only Git review. Provide its project `cwd`; choose uncommitted diff or a base ref.
7. Prompts must be self-contained and include expected evidence. Never provide secrets or unrelated conversation history. Verify important claims independently and do not treat queued/running as complete.
8. If a resumed session is busy, ask before forking.

## Delegated conversation attribution

A new task records the current Antigravity conversation ID/title using the documented local ConversationService when the host exposes them. Session history groups by that conversation and shows the delegated task title; search matches both. If the host/title is unavailable or the task predates attribution, show it under “未分类的历史委派” rather than guessing. Follow-ups inherit the originating delegated conversation.

## Limits

The sidebar has one read-only session-history view, not a separate task-history tab or message composer; batch/task status is obtained by ID. This is not native multi-agent messaging. Non-interactive Codex workers do not pause for user approval prompts.
