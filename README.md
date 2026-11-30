# Codex Agent for Antigravity

**macOS only · Windows support planned for a future release / 仅支持 macOS · Windows 计划在后续版本支持**

> A local Codex CLI peer for Antigravity: dispatch bounded background work, review changes, and browse delegated session history grouped by the originating conversation.
>
> 面向 Antigravity 的本地 Codex CLI 子代理插件：派发有并发限制的后台任务、审查代码变更，并按来源对话浏览委派会话历史。

[Features / 功能](#features--功能) · [Install / 安装](#install--安装) · [Usage / 使用](#usage--使用) · [Development / 开发](#development--开发) · [Security / 安全](#security--安全) · [Compatibility / 兼容性](#compatibility--兼容性)

## Features / 功能

- Persistent detached Codex workers, bounded queue, global and per-batch concurrency controls.
- Independent read-only batch tasks, native Git review, batch status and concise completion summaries.
- Searchable and paginated session history grouped by the Antigravity conversation that dispatched each task. Legacy sessions without saved provenance are kept unclassified.
- Failure categorization and **explicit-only** retry for eligible failed tasks; no automatic retries.
- Local diagnostics and preview-first cleanup for plugin-owned temporary files and safe worktrees.
- Read-only by default. Authorized writes run in a detached Git worktree and are never auto-merged.

- 持久化后台 worker、有限任务队列，以及全局/批次并发控制。
- 独立只读批量任务、原生 Git 审查、批次状态和简明完成摘要。
- 可搜索、可分页的会话历史，按派发任务的 Antigravity 对话归类；无法确认来源的旧会话会保留为未分类。
- 失败原因分类；符合条件的任务只能显式重试，不会自动重试。
- 本地诊断，以及先预览再清理插件拥有的临时文件和安全 worktree。
- 默认只读。经授权的写入在独立 Git worktree 中执行，不会自动合并。

## Compatibility / 兼容性

| Platform | Status |
| --- | --- |
| macOS | Supported / 当前支持 |
| Windows | Planned for a future release / 计划后续版本支持 |
| Linux | Not currently supported / 当前不支持 |

The server currently expects `python3` and the local Codex CLI. Windows-specific process lifecycle, paths, and worktree handling have not been implemented or tested.

服务当前依赖 `python3` 和本地 Codex CLI。Windows 专用的进程生命周期、路径和 worktree 处理尚未实现或测试。

## Requirements / 环境要求

- Antigravity with MCP Apps support.
- macOS and Python 3.10+ available as `python3`.
- Codex CLI installed and authenticated locally (`codex` on `PATH`).

- 支持 MCP Apps 的 Antigravity。
- macOS，以及命令名为 `python3` 的 Python 3.10+。
- 本地已安装并完成认证的 Codex CLI（`codex` 可从 `PATH` 找到）。

## Install / 安装

Clone this repository into Antigravity's user plugin directory. Do not rename the `codex-agent` folder: the MCP configuration resolves files relative to the plugin root.

将本仓库克隆到 Antigravity 的用户插件目录。请保留 `codex-agent` 目录名，因为 MCP 配置会以插件根目录为基准定位文件。

```bash
mkdir -p "$HOME/.gemini/config/plugins"
git clone https://github.com/zmei123/codex-agent-antigravity.git \
  "$HOME/.gemini/config/plugins/codex-agent"
```

Restart or refresh MCP servers in Antigravity, then open the **Codex** panel. If a plugin with this name is already installed, back up your local copy before replacing it.

在 Antigravity 中重启或刷新 MCP servers，然后打开 **Codex** 面板。如果已安装同名插件，替换前请备份本地版本。

> The plugin requires a local Codex installation and its own authentication. Installing this repository does not install Codex or provide credentials.
>
> 插件需要本机另行安装并认证 Codex。克隆本仓库不会安装 Codex，也不会提供任何凭据。

## Usage / 使用

- Ask the Antigravity agent to use Codex when you want to delegate work. Each task has a short title and an explicit scope.
- Batch only independent subtasks. Workers do not communicate with one another; the parent agent reviews and combines their results.
- Check a batch with its batch ID; inspect individual results by task ID. Eligible failures can be retried explicitly.
- The sidebar is a read-only history browser. It has no chat composer. Groups can be collapsed; history loads 20 sessions at a time by pulling past the bottom, up to 100 visible sessions. Search covers all delegated history.
- Configure global model, reasoning effort, and concurrency in the sidebar.

- 需要委派工作时，请明确让 Antigravity agent 使用 Codex，并为任务提供简短名称和明确范围。
- 仅把互相独立的子任务放进同一批次。worker 之间不会通信；由主 agent 检查并汇总结果。
- 使用批次 ID 查看整批状态，用任务 ID 查看单项结果。符合条件的失败任务可显式重试。
- 侧栏是只读会话历史浏览器，不提供聊天输入框。分组可折叠；每次下拉加载 20 条，最多显示 100 条；搜索覆盖全部委派历史。
- 可在侧栏设置全局模型、推理强度和并发上限。

## Safety model / 安全边界

- Delegation is opt-in; tasks are not submitted automatically.
- Execution is read-only by default. Writes require explicit authorization and use an isolated Git worktree from committed `HEAD`.
- There is no automatic merge, no automatic retry, and no automatic cleanup of user sessions or unmerged work.
- Cleanup is preview-first and only targets plugin-owned temporary data or verifiably safe worktrees.
- Batch workers are independent Codex CLI processes, not a shared-memory agent team.

- 委派需明确请求；插件不会自动提交任务。
- 默认只读。写入需要明确授权，并使用基于已提交 `HEAD` 的隔离 Git worktree。
- 不会自动合并、自动重试，也不会自动清理用户会话或未合并改动。
- 清理操作先预览，且仅针对插件拥有的临时数据或可验证安全的 worktree。
- 批次 worker 是相互独立的 Codex CLI 进程，不是共享记忆的 agent 团队。

## Development / 开发

```bash
python3 -m unittest discover -s tests -v
```

CI currently runs on macOS with Python 3.12. The suite uses temporary directories and mocked workers; it does not make model/API requests.

CI 当前在 macOS + Python 3.12 上运行。测试使用临时目录和模拟 worker，不会请求模型/API。

## License / 许可证

This project is licensed under the MIT License; see [LICENSE](LICENSE).

本项目采用 MIT 许可证，详见 [LICENSE](LICENSE)。
