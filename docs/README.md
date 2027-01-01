# 文档索引

[仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

MiniAgent 是面向日常编程的轻量终端工具，重点是可靠的核心能力、高效工具调用和方便使用。本目录按主题解释使用、实现和验证；开发 Agent 从根目录的 `AGENTS.md` 开始，按任务读取相关专题。

## 文档分工

| 文档 | 内容 | 适合何时阅读 |
| --- | --- | --- |
| [工程与文档规范](standards.md) | 硬门槛、审查提醒和审计命令 | 评审、拆分、收紧例外 |
| [轻量项目架构准则](project-architecture.md) | 可独立使用的起步方法、Python 样本、复杂度与阅读预算 | 单产品、少量发布单元 |
| [大型项目架构准则](large-project-architecture.md) | C 工程案例、变更影响、跨域契约、资源预算与故障恢复 | 多团队、多运行时或多版本 |
| [需求澄清](clarification.md) | 主流程优先、问答交接、实验数据与局限 | 决定是否使用 `/clarify` 或调整只读调查策略 |
| [知识库与配置](knowledge.md) | 文档导入、溯源、向量服务、检索和导出 | 管理语料、配置 Agent、使用多模态 Skill |
| [仓库首页](../README.md) | 项目概览、快速开始 | 首次了解项目 |
| [Agent 开发入口](../AGENTS.md) | 项目约定、任务到文档和代码的映射 | 开始仓库开发任务 |
| [开发指南](development.md) | 本地开发、验证、文档维护 | 修改代码或文档 |
| [使用指南](usage.md) | [目标模式](usage.md#目标模式)、[请求重试](usage.md#生命周期日志与请求重试)、协议选择、模型思考档位、联网模式、API key 与会话恢复 | 运行 MiniAgent |
| [Gemini 接入运维记录](gemini-integration-runbook.md) | CLIProxy 的 Antigravity 路由、服务验证与排错 | 维护 Google 订阅接入 |
| [架构与开发](architecture.md) | 消息阶段与结束判定、只读并行、上下文预算与自动压缩、增量保存和权限 | 理解内部机制 |
| [浏览器与集中存储](usage.md#本地浏览器) | 本机服务、工作目录、审批和会话 | 使用 Web 界面或查找日志 |
| [媒体输入](usage.md#图片输入) | 图片、音视频、剪贴板、截图和会话归档 | 发送或复用附件 |
| [Agent Skills](usage.md#agent-skills) | 系统 Skill、创建、校验、安装、更新和调用 | 复用任务指令 |
| [工具参考](tools.md) | 工具参数、文件编辑、分页及进程限制 | 使用或修改工具 |
| [终端交互](terminal.md) | 统一界面与 `terminal_app.py`、摘要与详情、快捷键、输入及设计参考 | 修改终端体验 |
| [分发与安装](distribution.md) | 构建、服务器分发、安装与升级 | 发布或部署 |

## 提案、历史计划与实验记录

| 文档 | 状态与范围 | 用途 |
| --- | --- | --- |
| [智能审批提案](approval-review-plan.md) | 授权证据、缓存成本和影子评估（暂缓） | 评估未来审批方案，不是已发布功能 |
| [通用编码工具效率改进计划](harness-efficiency-plan.md) | 历史 P0–P5 实施记录，当前参数见[工具参考](tools.md) | 回顾工具效率改进 |
| [任务效果评测](task-effectiveness.md) | 同题失败诊断、仓库组织对照、压缩与恢复 | 区分评分环境、任务质量及工具成本 |
| [Harness 实验](goal-harness-experiment.md) | 可恢复目标、长会话耗时、SWE-bench 逐题数据和对照方法 | 评估完成质量和成本 |
| [终端改进清单](terminal-plan.md) | 0.3.17 终端改进、流式响应和 Skill 验收 | 回顾当时的实机验证范围 |
| [验收记录](validation.md) | 已执行的验证、历史结果及未验证范围 | 评估验证证据 |

## 使用与维护路径

1. 从 [使用指南](usage.md) 运行一次任务，观察模型如何读取文件、调用工具并继续回答。
2. 阅读 [架构的一轮任务](architecture.md#一轮任务)，对照 `miniagent/core.py`、`messages.py` 和 `api.py` 追踪消息阶段、请求与结果。
3. 阅读 [工具参考](tools.md)，对照 `miniagent/tools/registry.py` 和 `processes.py` 理解参数校验、审批与真实执行。
4. 阅读 [架构的会话与恢复](architecture.md#会话与恢复) 和压缩说明，对照 `sessions.py`、`budget.py` 与 `tests/test_sessions.py`、`tests/test_turn_lifecycle.py`。
5. 按 [开发指南](development.md) 做一次小改动并验证；需要界面或部署知识时，再读取对应专题。

## 维护原则

根 `AGENTS.md` 保持简短的约定和导航；本索引负责文档地图；专题文档承载详细事实。实现行为以当前代码和测试为依据，历史验收不能替代本次验证。新增、重命名或删除专题时，更新入口及相关链接，具体规则见 [开发指南](development.md#文档维护)。
