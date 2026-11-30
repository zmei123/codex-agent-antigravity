# Security Policy / 安全政策

## Reporting / 报告问题

Please do not publish unpatched vulnerabilities or real credentials in public issues. Open a private GitHub security advisory if available, or contact the repository owner privately. Include a minimal reproduction and affected version, with secrets removed.

请勿在公开 issue 中披露尚未修复的漏洞或真实凭据。若可用，请通过 GitHub 私密安全公告联系；也可私下联系仓库维护者。报告中请提供最小复现和受影响版本，并移除所有秘密信息。

## Security boundaries / 安全边界

The plugin stores task metadata locally and invokes the user's local Codex CLI. Never commit local databases, session transcripts, tokens, or project data. Read-only is the default; authorized writes run in a detached worktree. Cleanup is explicit and preview-first.

插件在本地存储任务元数据并调用用户本机的 Codex CLI。请勿提交本地数据库、会话记录、令牌或项目数据。默认只读；经授权的写入在独立 worktree 中运行；清理必须显式确认且先预览。
