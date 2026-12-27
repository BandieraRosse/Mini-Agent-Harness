# Mini Agent Project Context

MiniAgent is a lightweight terminal coding tool focused on reliable execution, efficient tool calls, and convenient daily use. Codex is a reference for core capabilities and interaction quality.

这是仓库开发 Agent 的入口。项目以轻量、专业、可靠和高效为目标，逐步向 Codex 的核心工具能力靠拢。保持实现易维护，按实际需要引入抽象和依赖；教学演示不再是设计目标。模型接入与工具执行保持边界，便于后续扩展 OpenAI API。

## 开始工作

1. 阅读本文件；项目使用方式见 [README.md](README.md)，完整文档导航见 [docs/README.md](docs/README.md)。
2. 根据任务选择下面的专题，先读取相关实现与测试，再修改。无需一次读取全部文档。
3. 开发流程、验证方式和文档更新规则见 [开发指南](docs/development.md)。

## 按任务导航

| 任务 | 先读文档 | 主要代码 |
| --- | --- | --- |
| 终端需求澄清、实验依据和权限边界 | [需求澄清](docs/clarification.md) | `miniagent/clarification.py`、`miniagent/prompts/clarify.md`、`tests/test_clarification.py` |
| 语料库（可选 RAG）、Agent 和 Skill 管理 | [知识库与配置](docs/knowledge.md) | `miniagent/rag/`（默认禁用，`--enable-rag` 启用）、`profiles.py`、`management.py` |
| 理解 Agent 循环、上下文、会话和恢复 | [架构](docs/architecture.md) | `miniagent/context.py`、`prompts/`、`core.py`、`reply.py`、`messages.py`、`budget.py`、`api.py`、`sessions.py` |
| 配置模型、API key、启动与排错 | [使用指南](docs/usage.md)、[Gemini 接入运维记录](docs/gemini-integration-runbook.md) | `miniagent/config.py`、`settings.py`、`cli.py`、`model_menu.py`、`commands.py`、`capabilities.py`、`api.py`、`transport.py` |
| 浏览器与集中存储 | [使用指南](docs/usage.md#本地浏览器)、[架构](docs/architecture.md#会话与恢复) | `miniagent/web.py`、`web_assets/`、`storage.py`、`sessions.py` |
| 媒体输入、截图与附件恢复 | [图片输入](docs/usage.md#图片输入)、[架构](docs/architecture.md) | `miniagent/images.py`、`capture.py`、`core.py`、`sessions.py` |
| Skill 创建、安装、发现和读取 | [使用指南](docs/usage.md#agent-skills)、[架构](docs/architecture.md) | `miniagent/skills.py`、`skill_admin.py`、`system_skills/`、`core.py`、`tools/registry.py` |
| 文件工具、补丁、命令和后台任务 | [工具参考](docs/tools.md) | `miniagent/tools/`、`processes.py`、`security.py` |
| 终端显示、输入、快捷键和审批 | [终端交互](docs/terminal.md) | `miniagent/ui.py`、`terminal_app.py`、`input.py`、`presentation.py` |
| 智能审批可行性（暂缓） | [审批设计提案](docs/approval-review-plan.md) | 仅设计，不改变现有权限 |
| 终端与流式响应验收 | [实施清单](docs/terminal-plan.md) | `miniagent/terminal_app.py`、`presentation.py`、`api.py`、`chat.py`、`responses.py`、`protocol.py` |
| 构建、分发、安装和升级 | [分发与安装](docs/distribution.md) | `scripts/`、`pyproject.toml` |
| 了解已有验证及其局限 | [验收记录](docs/validation.md) | `tests/` |
| 目标执行、长会话性能与 SWE-bench 对照 | [Harness 实验](docs/goal-harness-experiment.md) | `miniagent/goals.py`、`miniagent/events.py`、`experiments/` |

## 开发约定

- Python 3.10+；核心优先使用标准库，终端直接依赖 `prompt-toolkit`，Skill 元数据由 `ruamel.yaml` 解析。新增依赖或抽象需改善可靠性、效率或维护成本，保持安装和分发轻量。
- `miniagent/` 是实现，`agent.py` 是兼容入口，`tests/` 是自动验证，`docs/` 是专题说明。
- 保持工具调用与 `tool_call_id` 对应的结果完整；恢复会话不能重放历史命令。新增工具同步维护 schema、参数校验、分派和相关测试。
- **旧会话最小兼容维护边界**：工具重构或退役时不长期保留旧工具的 schema 与执行实现；旧会话续聊时若模型再次调用已退役工具，直接走默认 `UNKNOWN_TOOL` 报错由模型改用当前工具继续，不阻断对话。仅在只读展示、摘要、上下文观察投影与统计侧（如 `presentation.py`、`budget.py`、`history_preview.py`、`usage.py` 的 `LEGACY_EDIT_TOOLS`）保留旧工具名识别，保证旧历史渲染与压缩正常；协议回放侧（如 `tool_protocol.py` 的 `replay_items()`）对存档的旧格式消息（如历史 `custom_tool_call`）保留最小安全降级，避免恢复旧会话抛异常。
- 优先使用显式消息阶段和回合控制信号。缺少阶段时，协议正常完成且具有有效正文的回复可以进入收尾检查。不能仅凭没有 tool call 判定结束。必需后台任务的终态必须先返回给模型。所有模型默认共用 256k token 估算窗口。
- 当前不实现交互式子进程 stdin/PTY 或安全沙箱；按轻量工具的核心执行能力推进。
- 文件修改和命令执行沿用现有审批边界；不要把 Shell 描述为安全沙箱。密钥不得写入日志、会话、文档或提交。
- 行为变化同步更新对应专题；导航变化同步更新本文件与文档索引。验收记录只写实际执行过的验证，并区分历史记录与当前结果。
- 开发质量检查见 [开发指南](docs/development.md#质量检查)。Windows 原生环境直接运行 `python scripts/dev.py check`，无需安装 Make。Linux/macOS 可用 `make check` 或同等的 Python 入口。首次使用先运行 `python scripts/dev.py dev` 或 `make dev`。新增或变差的复杂度超标项应先按职责重构，必要例外交代原因并审查基线差异。
- 默认 `python scripts/dev.py test`（同 `test-fast`）只跑快速集。迭代时按影响范围补专项测试，`test-changed --list` 先预览。提交前运行 `git diff --check`、`git diff --cached --check` 和 `python scripts/dev.py check`（复杂度、Ruff、快速集）；已启用仓库 pre-commit 时由钩子执行暂存检查和 `check`，不重复跑。完整核验可选：`test-full` 或 `check-full`，不要把全量回归放到发布阶段。Make 有同名入口。
- 测试默认 2 个线程调度独立解释器，`--jobs 1` 串行对照。保持同一集合的用例与断言一致，不自动重试、跳过失败或在同一进程并发修改全局状态。
- 功能分支可用 `python scripts/dev.py test-changed --base main --list` 预览选测范围。用 `python scripts/dev.py test-profile` 定位慢项，用 `python scripts/dev.py test-repeat --count 5 测试全名` 复现偶发失败。
- 以终端为主，本地浏览器仅有限支持，不要求新功能同步适配。浏览器专属测试不加入默认回归；涉及浏览器时按需运行 `make test-browser` 或 `python scripts/dev.py test-browser`。共享逻辑在完整回归中验证。

## 正式发布

- 主仓库只从干净的 `main` 部署。日常执行 `make deploy`，只读访问 Git。正式发布并创建标签使用 `make release VERSION=x.y.z`。服务器也从正式源安装。一个版本对应一个提交和一个 SHA-256。开发包仅用于预览，禁止手动覆盖 `dist/releases/`。
- 部署和发版默认不运行测试、试装或额外核验。需要独立试装、服务回读和启动器核验时显式加 `VERIFY=1`。保留来源、版本、包摘要和失败恢复保护。
- 先同步版本号和 CHANGELOG，提交后按 [分发指南](docs/distribution.md#4-发布更新) 发布并核对标签。已发布版本有变动时递增版本号。回滚用 `make rollback VERSION=x.y.z`。

## Windows / PowerShell 文本编辑

- 本仓库主要在原生 Windows / PowerShell 下开发，以下约定供 Codex 等开发 Agent 遵循。源码、Markdown、JSON、TOML 等文本按 UTF-8 处理，不依赖 Windows PowerShell 5.1 的默认编码。
- 使用 `Get-Content`、`Set-Content`、`Out-File` 处理文本时显式指定 UTF-8；不要用默认编码的重定向写入仓库文件。PowerShell 5.1 的 `-Encoding UTF8` 会写入 BOM；写回时保留原文件 BOM 状态，必要时使用显式配置编码的 .NET 或 Python 文件 API。
- 不要将含中文或其他非 ASCII 字符的 PowerShell here-string 经管道传给 `python -` 等原生程序。管道标准输入与文件编码是不同边界，仅指定 Python 文件编码不能防止字符损坏；此类脚本优先用 `apply_patch` 创建 UTF-8 脚本文件后执行。
- 小范围编辑优先使用 `apply_patch`。脚本化修改优先使用结构化定位或短 ASCII 锚点，避免经 PowerShell 传递长中文段落做精确替换。Python 读写显式指定 `encoding="utf-8"`，已有 BOM 时使用 `utf-8-sig`；保留原有 CRLF/LF 和 BOM，注意文本 API 的默认换行转换，不做无关的全文件重写或编码规范化。
- 精确匹配或补丁失败后，先以 UTF-8 重新读取相关区域，核对磁盘上的内容后再修改，不猜测原文或反复重试旧文本。发现乱码或问号替换时，停止受影响的写入，先修正传输或解码方式。
- 修改后查看 `git diff` 并运行 `git diff --check`，确认中文可读、改动范围正确，没有意外 BOM、换行变化或无关重写；文档修改另检查相关链接与内容一致性。

## 指令与文档的加载边界

本文件约束本仓库的开发。`miniagent/prompts/instructions.md` 是程序内置的运行指令，修改它会影响 MiniAgent 的行为。

MiniAgent 按顺序加载用户目录 `AGENTS.md`（若存在）、目标目录根 `AGENTS.override.md` / `AGENTS.md` / `Agent.md`（择一）以及同目录追加的 `AGENTS.local.md`（git 忽略，用于本机路径等私有开发说明）；不会自动展开 Markdown 链接或 `@path` 引用。本文件中的链接是按需阅读入口；若使用未自动加载 `AGENTS.local.md` 的工具，涉及本机环境或路径时请按需读取该文件。具体机制见 [架构](docs/architecture.md)。
