# Mini Agent Project Context

MiniAgent 是轻量终端编程助手，重视可靠执行、工具效率和日常体验，以 Codex 为能力参考，不以教学演示为目标。模型适配与工具执行保持边界。

## 开始工作

先按任务读相关实现与测试，无需通读文档。[项目用法](README.md) · [文档索引](docs/README.md) · [开发指南](docs/development.md) · [工程规范](docs/standards.md)。跨项目参考：[轻量架构与复杂度预算](docs/project-architecture.md) · [大型架构与依赖治理](docs/large-project-architecture.md)。示例数据不替代本仓库工程规范。

## 按任务导航

实现相对 `miniagent/`，对应测试在 `tests/`。[领域与测试表](docs/architecture.md#跨模块状态与验证入口)标明状态所有者、提交点和失败边界。

| 任务 | 先读文档 | 代码入口 |
| --- | --- | --- |
| 回合、上下文、会话 | [架构](docs/architecture.md) | `core.py`、`reply.py`、`messages.py`、`budget.py`、`compaction.py`、`sessions.py` |
| 模型、启动与排错 | [使用指南](docs/usage.md)、[Gemini 运维](docs/gemini-integration-runbook.md) | `cli.py`、`config.py`、`settings.py`、`capabilities.py`、`api.py`、`transport.py`、`retry.py` |
| 终端与流式响应 | [交互](docs/terminal.md)、[历史清单](docs/terminal-plan.md) | `ui.py`、`terminal_app.py`、`terminal_stream.py`、`input.py`、`presentation.py`、`chat.py`、`responses.py` |
| 文件、命令、后台任务 | [工具参考](docs/tools.md) | `tools/`、`processes.py`、`command_output.py`、`security.py` |
| 浏览器与附件 | [浏览器](docs/usage.md#本地浏览器)、[图片](docs/usage.md#图片输入) | `web.py`、`web_assets/`、`storage.py`、`images.py`、`capture.py` |
| Skill、Agent、可选 RAG | [Skills](docs/usage.md#agent-skills)、[知识库](docs/knowledge.md) | `skills.py`、`skill_admin.py`、`system_skills/`、`profiles.py`、`rag/`（默认关闭） |
| 澄清与审批 | [澄清](docs/clarification.md)、[审批提案](docs/approval-review-plan.md) | `clarification.py`、`prompts/clarify.md`；智能审批暂缓，不改变权限 |
| 目标与评测 | [目标模式](docs/usage.md#目标模式)、[Harness 实验](docs/goal-harness-experiment.md)、[任务效果](docs/task-effectiveness.md)、[验收记录](docs/validation.md) | `goals.py`、`goal_commands.py`、`reply.py`、`events.py`、仓库 `experiments/` |
| 安装与发布 | [分发指南](docs/distribution.md) | 仓库 `scripts/`、`pyproject.toml` |

## 开发约定

- Python 3.10+，`agent.py` 为兼容入口。核心优先标准库，终端用 `prompt-toolkit`，Skill 元数据用 `ruamel.yaml`。新增依赖和抽象须有实际收益，保持轻量。
- 工具调用与 `tool_call_id` 结果完整配对，恢复不重放历史命令。新工具同步 schema、校验、分派与测试。退役工具不保留执行路径或 schema；新调用返回 `UNKNOWN_TOOL`，旧会话仅保留只读展示、统计、观察投影和协议回放的[最小安全降级](docs/architecture.md#编辑协议与回合证据)。
- 优先显式阶段和回合信号；无阶段时协议正常完成且有有效正文才能进入收尾检查。不能仅凭没有工具调用判定结束。必需后台任务终态先返回模型。所有模型默认使用 300k 估算窗口，按总输入触发自动压缩，阈值最高 256k。
- 保持文件和命令审批边界；Shell 不是沙箱。当前不实现安全沙箱或交互式子进程 stdin/PTY。密钥不得进入日志、会话、文档或提交。
- 行为变化同步专题，导航变化同步本文件与文档索引。验收记录只写实际验证，区分历史与当前结果。复杂度新增或变差先按职责重构，必要例外说明原因并审查基线差异。

## 验证

Windows 原生用 `python scripts/dev.py <任务>`，其他平台也可 `make <任务>`。首次 `dev`；默认 `test` 只跑快速集，按影响补专项，`test-changed --list` 预览，`audit --changed` 查阅读成本。保持测试、断言和进程隔离，不自动重试或跳过失败。终端优先，浏览器有限支持，专属测试按需 `test-browser`。

提交前 `git diff --check`、`git diff --cached --check`、`python scripts/dev.py check`。仓库钩子启用时由其执行后两项，不重复跑。可选 `check-full` 完整核验，不推迟到发布时。

## 正式发布

- 主仓库只从干净的 `main` 部署。日常执行 `make deploy`，只读访问 Git。正式发布并创建标签使用 `make release VERSION=x.y.z`。服务器也从正式源安装。一个版本对应一个提交和一个 SHA-256。开发包仅用于预览，禁止手动覆盖 `dist/releases/`。
- 部署和发版默认不运行测试、试装或额外核验。需要独立试装、服务回读和启动器核验时显式加 `VERIFY=1`。保留来源、版本、包摘要和失败恢复保护。
- 先同步版本号和 CHANGELOG，提交后按 [分发指南](docs/distribution.md#4-发布更新) 发布并核对标签。已发布版本有变动时递增版本号。回滚用 `make rollback VERSION=x.y.z`。

## Windows / PowerShell 文本编辑

- Windows PowerShell 5.1 读写源码、Markdown、JSON、TOML 显式 UTF-8，不用默认重定向写文件。`-Encoding UTF8` 写入带 BOM；保留原 BOM 与 CRLF/LF，必要时用显式编码的 Python 或 .NET API。
- 非 ASCII here-string 不经管道传给 `python -`，改用 UTF-8 脚本。小改用精确编辑，批处理优先结构定位或短 ASCII 锚点。
- 匹配失败先以 UTF-8 重读，不猜原文；发现乱码或问号替换停止受影响的写入并修正编码。检查 `git diff`、中文、换行和改动范围；文档另核对链接与内容。

## 指令与文档的加载边界

本文件约束本仓库的开发。`miniagent/prompts/instructions.md` 是程序内置的运行指令，修改它会影响 MiniAgent 的行为。

MiniAgent 按顺序加载用户目录 `AGENTS.md`（若存在）、目标目录根 `AGENTS.override.md` / `AGENTS.md` / `Agent.md`（择一）以及同目录追加的 `AGENTS.local.md`（git 忽略，用于本机路径等私有开发说明）；不会自动展开 Markdown 链接或 `@path` 引用。本文件中的链接是按需阅读入口；若使用未自动加载 `AGENTS.local.md` 的工具，涉及本机环境或路径时请按需读取该文件。具体机制见 [架构](docs/architecture.md)。
