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
- Use `codex_workflow_create/read/update` for durable parent-task state. Pass `workflow_id`, stable `logical_task_id`, and a concise per-task `context` to `codex_run` or `codex_run_batch`; native `codex_review` does not accept context packages. Same-workflow/same-logical-task follow-ups resume the saved session, while unrelated task IDs start fresh.
- `codex_diagnose(cwd?)`: inspect local CLI/login signals, project readability, DB health, queue depth and concurrency without a model request.
- `codex_cleanup_preview(task_id)`: preview cleanup candidates. In the Codex panel, removal requires explicit confirmation. Never force-remove or automatically clean a worktree.
- `codex_workflow_create(title?, goal, acceptance_criteria?, constraints?, project_instructions?, relevant_files?, confirmed_facts?, decisions?, open_questions?)`, `codex_workflow_read(workflow_id)`, `codex_workflow_update(workflow_id, expected_revision, patch)`: create/read revisioned parent-task state and update it without losing concurrent changes. Add only relevant, verified context; never paste the full parent conversation.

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

## Context handoff

Create one workflow record for a multi-step parent task. Store only the goal, acceptance criteria, explicit constraints, relevant project instructions, verified facts/decisions, open questions and subtask plan. Increment workflow revisions with the revision returned by read/create; stale updates are rejected. Never copy the full parent transcript or sibling Codex transcripts into a child context.

Each child gets its own bounded context package. The configured default budget is 256K serialized characters (128K, 256K, 512K, or 1M configurable in the sidebar). The task instruction, constraints, project instructions, verified facts, decisions and file references are prioritized; optional context is reduced first, and an oversized core task is rejected rather than silently losing requirements. Results are normalized to conclusion, evidence, files, changes, verification, unresolved items and next steps; unparseable replies are preserved as the conclusion text.

Codex CLI 0.172.0 was checked locally: `codex exec resume SESSION_ID PROMPT` is supported. Resume is attempted only for the same workflow/logical-task pair, project and sandbox, with a valid saved session ID. When resuming the exact synced native session, only incremental workflow deltas (new facts, decisions, files, and the new instruction) are sent to preserve Codex prompt cache; a definite missing-session error or explicit retry automatically falls back to the saved full context and summary. Workflow subtasks fence updates by active dispatch ID so stale superseded workers cannot overwrite newer results, and orphaned `queued` tasks without a worker PID are automatically relaunched (up to 3 attempts) by outbox recovery. Session turns/tokens are read from the local Codex session record; once a session reaches its derived threshold (turn limit based on context budget or 4× budget tokens), the next related attempt starts a new session with a saved summary. Original Codex session files are not deleted.

## Limits

The sidebar has one read-only session-history view, not a separate task-history tab or message composer; batch/task status is obtained by ID. This is not native multi-agent messaging. Non-interactive Codex workers do not pause for user approval prompts.
