# Contributing / 参与贡献

Thanks for helping improve Codex Agent for Antigravity. / 感谢你帮助改进本插件。

## Current scope / 当前支持范围

- The supported runtime is macOS. Windows support is planned, but process management and filesystem behavior must be designed and tested before claiming support.
- Keep task execution read-only by default. Any write path must require explicit authorization and use an isolated Git worktree.
- Never add credentials, local session transcripts, task databases, or private project data.

- 当前运行环境仅支持 macOS。Windows 支持尚在计划中；在宣称支持前，必须设计并测试进程管理与文件系统行为。
- 默认保持只读执行。任何写入路径都必须要求明确授权，并使用隔离的 Git worktree。
- 不要提交凭据、本机会话记录、任务数据库或私人项目数据。

## Before submitting / 提交前检查

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile bin/codex_server.py bin/job_manager.py bin/operations.py
```

Describe the behavior change, safety implications, and tests in your pull request. / 请在 Pull Request 中说明行为变化、安全影响和测试结果。
