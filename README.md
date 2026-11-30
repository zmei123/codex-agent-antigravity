# Codex Agent for Antigravity

## 中文

**当前只支持 macOS。Windows 版本计划后续推出。**

这是一个让 Antigravity 调用你本机 Codex CLI 的插件。你可以把代码任务交给 Codex，在侧栏查看任务结果和会话记录。

### 功能

- 后台运行 Codex 任务；支持独立任务批量派发和并发限制。
- 只读审查 Git 改动，并查看批次状态和结果摘要。
- 按派发任务的 Antigravity 对话整理 Codex 会话；支持搜索和分页。
- 失败任务可手动重试；不会自动重试。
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
- 侧栏是只读历史记录，没有聊天输入框。滚到列表底部后继续下拉，可每次加载 20 条，最多显示 100 条；搜索会查询全部委派历史。
- 全局模型、推理强度和并发数可在侧栏设置。

### 兼容性

| 系统 | 状态 |
| --- | --- |
| macOS | 当前支持 |
| Windows | 计划后续版本支持 |
| Linux | 暂不支持 |

### 开发测试

```bash
python3 -m unittest discover -s tests -v
```

## English

**macOS only for now. Windows support is planned for a future release.**

This plugin lets Antigravity use the Codex CLI installed on your Mac. Delegate coding tasks to Codex, then review task results and session history in the sidebar.

### Features

- Run Codex tasks in the background, with independent batch dispatch and concurrency limits.
- Review Git changes in read-only mode and inspect batch status and summaries.
- Browse Codex sessions grouped by their originating Antigravity conversation; search and pagination are supported.
- Retry eligible failed tasks manually. Retries are never automatic.
- Write tasks require explicit authorization and run in a separate Git worktree. Changes are never auto-merged.
- Cleanup is preview-first; user sessions and unmerged changes are not automatically deleted.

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
```

## License

MIT. See [LICENSE](LICENSE).
