# Codex Agent for Antigravity

## 中文

**当前只支持 macOS。Windows 版本计划后续推出。**

这是 Antigravity 的本地 Codex CLI 插件。把代码任务交给 Codex 后，可以在侧栏查看任务、结果和会话记录。多步骤工作流会为子任务整理独立上下文、保存进度，并在相关后续任务中按增量续接 Codex 会话；不会把整段主对话复制给每个子代理。

### 功能

- 后台运行 Codex 任务；支持独立任务批量派发和并发限制；孤儿排队任务会自动补拉起（防进程未启动卡死）。
- 只读审查 Git 改动，查看批次状态、结果摘要和子代理未解决的待确认项。
- 侧栏按来源 Antigravity 对话分组展示 Codex 会话，支持顶部全量状态筛选（全部 / 进行中 / 已完成 / 异常）、搜索和分页。
- 失败任务支持卡片快捷重试或右键手动重试；不会自动重试；旧派发结果会被 Dispatch 围栏拦截，不覆盖最新重试结果。
- 写入任务需要明确授权，并在独立 Git worktree 中运行；不会自动合并。
- 清理前先显示预览，不会自动删除用户会话或未合并改动。

### 安装

**最简单的方法：把当前 GitHub 仓库页面链接发给 Antigravity，让它帮你安装。**

也可以在终端运行：

```bash
mkdir -p "$HOME/.gemini/config/plugins"
git clone https://github.com/zmei123/codex-agent-antigravity.git \
  "$HOME/.gemini/config/plugins/codex-agent"
```

安装后，在 Antigravity 中刷新 MCP servers，再打开 Codex 侧栏。如果已有同名插件，请先备份旧目录。

插件要求你在 macOS 上安装 `python3`（3.10 或更新版本）和 Codex CLI，并完成 Codex 登录。安装本插件不会替你安装或登录 Codex。

### 使用

- 想委派任务时，告诉 Antigravity 使用 Codex。
- 批量任务应彼此独立；不同 Codex worker 不会互相交流。
- 可按批次 ID 查看整批状态，按任务 ID 查看具体结果。
- 侧栏是只读历史记录，没有聊天输入框。顶部筛选栏基于全量统计并由后端先筛再分页；滚到列表底部后继续下拉，可每次加载 20 条，最多显示 100 条；搜索会查询全部委派历史。
- 全局模型、推理强度、并发数和上下文预算收纳在侧栏底部设置栏中。每个子代理的上下文预算默认 256K 字符，可选 128K、256K、512K 或 1M。
- 多步骤任务可用 `codex_workflow_create` 创建，用 `codex_workflow_read/update` 管理状态。子任务各自获得相关上下文，进度、Codex session ID 和结构化结果会保存下来；不会把整段主对话复制给每个子代理。
- 传入相同 `workflow_id`、稳定的 `logical_task_id`、项目和权限配置时，后续任务会增量续接原 Codex 会话（仅补发新增事实/决策与新指令，保住 Prompt Cache）。会话不可用或达到长度阈值时，系统会自动回退为完整上下文并带上保存的摘要开启新会话；不会删除原始 Codex 记录。
- 更新 workflow 时要使用最新 `revision`；过期更新会被拒绝。互相矛盾的事实或决策会标为待核实。

### 兼容性

| 系统 | 状态 |
| --- | --- |
| macOS | 当前支持 |
| Windows | 计划后续版本支持 |
| Linux | 暂不支持 |

### 开发测试

```bash
python3 -m unittest discover -s tests -v
node --test tests/test_sidebar_preferences.cjs
```

## English

**macOS only for now. Windows support is planned for a future release.**

This is a local Codex CLI plugin for Antigravity. Delegate coding work to Codex, then review tasks, results, and session history in the sidebar. For multi-step workflows, it prepares a separate context for each subtask, saves progress, and continues related Codex sessions incrementally when possible. It does not copy the full parent conversation to every worker.

### Features

- Run Codex tasks in the background with independent batch dispatch, concurrency limits, and outbox recovery for orphaned queued tasks.
- Review Git changes in read-only mode and inspect batch status, summaries, and unresolved items.
- Browse Codex sessions grouped by their originating Antigravity conversation with backend status filtering (All / Active / Done / Issue), search, and pagination.
- Retry eligible failed tasks manually from the card or context menu. Retries are never automatic, and dispatch fencing drops stale worker writes from superseded attempts.
- Write tasks require explicit authorization and run in a separate Git worktree. Changes are never auto-merged.
- Cleanup is preview-first; user sessions and unmerged changes are not automatically deleted.
- Create a workflow record with `codex_workflow_create`, then manage it with `codex_workflow_read/update`. Each subtask gets relevant context; progress, Codex session IDs, and structured results are saved without copying the full parent conversation to every worker.
- Related follow-up work resumes the synced Codex session with incremental deltas to preserve prompt cache and tool memory. If a session is unavailable or reaches its size threshold, the task falls back to full context and a saved summary in a fresh session. Original Codex records are kept.
- Workflow updates use the latest `revision`. Conflicting facts or decisions are marked for verification.
- Each sub-agent has a 256K-character context budget by default. Choose 128K, 256K, 512K, or 1M in the sidebar.

### Installation

**The easiest option: give Antigravity the URL of this GitHub repository page and ask it to install the plugin for you.**

Or install from Terminal:

```bash
mkdir -p "$HOME/.gemini/config/plugins"
git clone https://github.com/zmei123/codex-agent-antigravity.git \
  "$HOME/.gemini/config/plugins/codex-agent"
```

After cloning, refresh MCP servers in Antigravity and open the Codex sidebar. Back up an existing plugin directory with the same name before replacing it.

You need `python3` 3.10+ and the Codex CLI installed and signed in on your Mac. Installing this plugin does not install Codex or sign you in.

### Compatibility

| Platform | Status |
| --- | --- |
| macOS | Supported |
| Windows | Planned for a future release |
| Linux | Not currently supported |

### Development tests

```bash
python3 -m unittest discover -s tests -v
node --test tests/test_sidebar_preferences.cjs
```

## License

MIT. See [LICENSE](LICENSE).
