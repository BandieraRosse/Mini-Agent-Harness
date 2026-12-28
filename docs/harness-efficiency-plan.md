# 通用编码工具效率改进计划

> 历史实施记录。工具集合、默认参数和预算以[工具参考](tools.md)为准。

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

**状态：P0、P1（含 RAG 隔离默认禁用）、P2、P3、P4 与 P5 已全部实施。** 本文档记录面向日常通用编码场景的 Harness 工具效率改进路线，目标是在不削弱 MiniAgent 原子写入、跨平台检索、安全边界与审批机制的前提下，降低无效工具调用、减少上下文膨胀、稳定 Prompt Cache 命中并消除编辑摩擦。

## 问题依据（剥离实验干扰后的实测差距）

在同模型（`gpt-5.6-luna` / `high` / `16384`）36 道配对任务的本地数据中，即便只看零澄清的纯编码模式（`Direct-066`），MiniAgent 相比 Pi（`v0.73.1`）在工具调用密度和固定上下文体积上仍存在明显摩擦：

- **调用密度**：纯编码 `Direct-066` 平均每题需 **16.58 次 LLM 请求、31.33 次工具调用**（`tools/req = 1.91`，单次请求平均 Prompt 14,353 token）；Pi 编码阶段平均仅 **6.31 次请求**，即便合并澄清与编码两阶段，全部工作区读写改调用合计也仅 **11.81 次**（扣除 Pi 透传观察缓存与无检索工具的实验差异后，MiniAgent 工具调用密度仍是 Pi 的约 2 倍）。
- **固定上下文开销**：实测 MiniAgent 默认全量（25 工具）固定前缀达 **~7,017 est_tok**（`instructions.md` ~1,955 tok + schemas ~5,062 tok），核心编码集（14 工具）仍需 **~4,746 est_tok**；Pi 默认核心（4 工具 `read/bash/edit/write`）仅 **~900 est_tok**。尽管 MiniAgent 已通过 `active_instructions()` 按工具裁剪段落且长会话有 Prompt Cache（约 89% 命中），但过宽的工具表面积和细碎的防御性规范增加了模型选工具的决策税与触发 Harness 校验错误的概率。

## 改进路线图

### P0：直接减少无效轮次与编辑重试（已落地）

1. **提高 `read_file` 单次读取吞吐（已完成）**
   - 位置：`miniagent/tools/files.py`、`miniagent/tools/registry.py`
   - 落地：默认 `limit` 从 `200` 提升至 `600`（上限 `2000`），`read_file` 字符上限从 `24,000` 放宽至 `48,000`（其他检索工具保持 `24,000` 安全上限）。
2. **重构并精简文件编辑工具集（已完成，4 → 2）**
   - 位置：`miniagent/tools/files.py`、`miniagent/tools/edits.py`、`registry.py`、`tool_protocol.py`、`edit_recovery.py`、`tool_errors.py`
   - 落地：收拢为 `write_file(path, content)` 与 `edit_file(path, edits)`，退役 `create_file`/`replace_text`/`apply_patch`/`repair_patch` 及 Lark 语法与补丁状态机；最小旧会话兼容准则已写入 `AGENTS.md`。
3. **放宽 `run_command` 默认输出预算（已完成）**
   - 位置：`miniagent/tools/registry.py`、`miniagent/processes.py`
   - 落地：默认输出上限从 `success 4096 B / failure 8192 B` 放宽至 `success 16384 B / failure 24576 B`（保留尾部优先策略）。

### P1：收紧工具表面积、指令瘦身与 RAG 隔离（已落地）

4. **会话级条件工具按需暴露（已完成）**
   - 位置：`miniagent/tools/registry.py`、`miniagent/tools/messaging.py`、`miniagent/core.py`、`miniagent/prompts.py`
   - 落地：单会话纯编码场景下仅暴露 **10 个核心工具**（`list_directory`、`find_files`、`search_text`、`read_file`、`list_symbols`、`write_file`、`edit_file`、`run_command`、`poll_command`、`cancel_command`）；`list_sessions`/`send_message` 仅在同工作区存在其他活跃会话、待处理邮件、历史协作记录或配置显式指定时暴露；`read_history` 仅在存在压缩历史或配置显式指定时暴露；`read_tool_result` 仅在发生结果截断/压缩或配置显式指定时暴露；`Context and recovery` 指令段同步纳入按工具筛选。
5. **瘦身 `instructions.md` 与 schema 描述（已完成）**
   - 位置：`miniagent/prompts/instructions.md`、`miniagent/tools/registry.py`
   - 落地：全量 `instructions.md` 从 `~1,910 est_tok` 降至 `1,448 est_tok`（单会话纯编码裁剪后 `999 est_tok`）；单会话纯编码固定前缀（指令 + 10 个核心 schema）从优化前 `~4,746 est_tok` 降至 **`3,275 est_tok`**（指令 `999` + schemas `2,276`）。
6. **RAG / 文档库代码隔离与默认禁用（已完成）**
   - 位置：`miniagent/rag/`（`__init__.py`、`documents.py`、`embedding.py`、`knowledge.py`、`tools.py`、`management.py`）、`miniagent/cli.py`、`miniagent/management.py`、`miniagent/profiles.py`、`pyproject.toml`、`scripts/build_release.py`
   - 落地：语料库、文档解析与向量检索实现整体迁入 `miniagent/rag/`（原顶层模块保留薄兼容别名），默认关闭；需显式传入 `--enable-rag` 或设置 `MINIAGENT_ENABLE_RAG=1` 启用。关闭时不暴露语料工具、不扫描语料库，`/corpus`、`/embedding`、Web `/documents` 与 `/skills link` 均返回明确提示，同时保持 `/skills` 与 `/agent` 正常工作。

### P2：模型侧观察去 JSON 转义（已落地）

7. **`read_file` 与 `run_command`/`poll_command` 模型侧观察采用轻量纯文本（已完成）**
   - 位置：`miniagent/budget.py`
   - 落地：`model_observation()` 对非空 `read_file` 正文与命令 `output`/`output_tail` 输出 `<首行紧凑元数据 JSON>\n<原始正文>`（同时存在首尾时以 `[... omitted ...]` 分隔），消除 `\n`、`\"`、`\\` 二次 JSON 转义；归档 JSON 保持不变，`preview_result()`、`tool_statistics()` 与压缩 `message_detail()` 通过 `parse_observation()` 完整保留运行元数据与精确体积统计。
   - 离线实测：在 `core.py`/`registry.py`/`budget.py`/`processes.py` 4 个仓库核心文件上，仅字符估算口径即减少 4.0%–5.8%（实际 BPE 对引号/反斜杠/换行丰富的代码收益更高），且模型可直接按原始源码构造 `edit_file`。

### P3：KV Cache 稳定性、估算校准与前缀零突变（已落地）

8. **预算估算剥离不透明加密推理密文（已完成）**
   - 位置：`miniagent/budget.py`
   - 落地：`request_size()` 通过 `_budget_payload()` 在估算 Responses 请求体积时剥离不透明 Base64 `reasoning.encrypted_content` 字段，防止加密推理块导致本地 token 估算虚高与过早压缩；`PromptCalibration._digest()` 仍校验完整消息前缀。
9. **Responses 会话级 `prompt_cache_key` 路由粘性与自动回退（已完成）**
   - 位置：`miniagent/responses.py`、`miniagent/capabilities.py`、`miniagent/api.py`、`miniagent/core.py`
   - 落地：非 DeepSeek 官方 Responses 请求默认附带稳定的会话级 `prompt_cache_key`（`miniagent-<sha256(workspace\0id)[:24]>`），提升网关/推理集群的 KV Cache 路由命中；若上游明确拒绝该参数，客户端自动去掉并仅在当前客户端记住回退。
10. **消除会话中途固定前缀与工具 Schema 突变（已完成）**
    - 位置：`miniagent/tools/registry.py`、`miniagent/tools/messaging.py`、`miniagent/core.py`
    - 落地：
      - `/sudo` 不再动态修改 `run_command` Schema，改为请求尾部注入临时运行时提示（`sudo_notice()`）；
      - 拆分静态 Skill 目录（`base_skill_catalog()`）与按回合注入的 `$skill` 显式提醒（`turn_skill_notice()`，插入当前回合之前，保持跨轮与压缩后前缀稳定且不遮挡尾部工具结果）；
      - `messaging_exposed()` 仅在首次计费请求前或刚压缩后探测环境 peer，防止会话中途另开终端触发工具 Schema 变更击穿缓存（收到实际 `peer_id` 消息仍可解锁）。

### P4：发现类观察纯文本化、缓存安全去重、微命令引导与审计增强（已落地）

11. **发现类工具观察纯文本化（已完成）**
    - 位置：`miniagent/budget.py`
    - 落地：对非空 `search_text`（命中列表与 `files_only`）、`list_directory`（目录加 `/`）、`find_files`、`list_symbols`（`kind name start-end`）统一投影为 `<首行紧凑元数据 JSON>\n<原始纯文本>`，空列表保持紧凑 JSON，进一步压缩检索类工具的上下文体积；完整归档 JSON 与本地渲染/统计保持不变。
12. **缓存安全的 `read_file` 重复读取去重（已完成）**
    - 位置：`miniagent/budget.py`
    - 落地：`model_history()` 对活跃未截断窗口内已出现且路径、行区间与内容 SHA-256 一致的后续 `read_file`（`>= 200` 字符）替换为紧凑指针 `{"ok": true, "path": ..., "lines": [start, end], "unchanged_since": "<earlier_call_id>"}`；绝不改写历史早先消息以保护 KV Cache 前缀，若前次读取已被 `preview_count` 截断则自动保留后续全文。
13. **微命令合并引导、只读并发放宽与 `/usage` 效率诊断（已完成）**
    - 位置：`miniagent/prompts/instructions.md`、`miniagent/tools/registry.py`、`miniagent/tools/dispatch.py`、`miniagent/usage.py`
    - 落地：提示词引导合并关联只读 Shell 检查为复合命令、`read_file` 已知区段优先使用 `offset` + 较小 `limit`；只读并发线程池上限从 `4` 放宽至 `min(8, len(batch))`；`/usage` 新增缓存命中率、中途缓存骤降次数（`cache_drops`）及连续单条 `run_command` 往返统计（`max_cmd_streak` / `micro_cmd_turns`），便于持续定位模型/Harness 侧效率瓶颈。

### P5：编辑失配上下文、命令观察清洗、Schema 瘦身与压缩过期快照降权（已落地）

14. **`edit_file` 失配附带局部源码窗口（已完成）**
    - 位置：`miniagent/tools/edits.py`、`miniagent/budget.py`
    - 落地：单处/多处 `not_found`（附 `near_line` 前后合并行号窗口）与 `ambiguous`（附候选行 ±1 上下文块）直接返回经先脱敏再限长的 `context` 字段，并在 `model_observation()` 投影为 `<紧凑元数据 JSON>\n<原文窗口>`，避免为修一处失配额外发起一轮 `read_file`。
15. **命令输出投影清洗与失败增量轮询首尾保底（已完成）**
    - 位置：`miniagent/budget.py`、`miniagent/processes.py`
    - 落地：`_project_command()` 在模型投影层剥离 ANSI/OSC 转义码、折叠 `\r` 覆盖型进度行并压缩连续空行（归档原文与字节偏移不变）；增量 `poll_command` 观察到失败结束且未读输出超限时同步返回首尾预览（head 25% + tail 75%），一次给出首因与尾部汇总。
16. **固定前缀 Schema 精简与 `run_command` 隐藏 `yield_time_ms`（已完成）**
    - 位置：`miniagent/tools/registry.py`、`miniagent/prompts/instructions.md`、`docs/tools.md`
    - 落地：保持单会话工具 Schema 全程静态以保护 KV Cache，同时精简核心工具（尤其是 `run_command`/`poll_command`/`search_text`/`read_file`）的冗余参数描述；并在 `run_command` 暴露 `background` 布尔参数、隐藏 `yield_time_ms`（`self._specs` 与执行层仍保留兼容，同 `poll_command` 隐藏 `wait_ms` 的策略），避免 GPT-5.6/Codex 类模型因同名参数先验对普通命令传 `yield_time_ms=1000` 触发提前返回与纯 `poll_command` 空转轮次。
17. **压缩阶段过期 `read_file` 快照联合识别与降权（已完成）**
    - 位置：`miniagent/tools/files.py`、`miniagent/stale_reads.py`、`miniagent/compaction.py`、`miniagent/core.py`、`miniagent/prompts/compact.md`
    - 落地：`read_file` 在归档结果记录 `mtime_ns`（`model_observation()` 剥离，不发给模型）；压缩时 `stale_read_ids()` 联合历史写入/覆盖式重读与磁盘文件当前 `mtime_ns` 判定过期快照，在索引标注 `[stale]` 并在 `apply_plan()` 自动 `recent` 阶段跳过纯过期读档组、裁剪混合组中的过期读档至单行存根（显式 `keep` 与 `check_view` 调用配对仍完全保留）。

### P5 续：参数兼容与定位切片

18. **入参宽容归一化与 `list_symbols` 彻底退役（已完成）**
    - 位置：`miniagent/tools/registry.py`、`miniagent/tools/files.py`、`miniagent/clarification.py`、`miniagent/collaboration.py`、`docs/tools.md`
    - 落地：
      - `normalize_arguments()` 对可选目录/过滤参数空串（`path`/`cwd`/`pattern`/`include_glob`）回落默认值，对 `search_text` 的超界 `context_lines`/`limit` 温和钳制至上限，并宽容处理 `pattern` 别名、字符串化 JSON `queries` 与空 `query` 搭配 `queries`，保持必填路径、正则单 `query` 约束与安全边界不变；
      - 结合实测（359 次真实大仓库工具调用中 `list_symbols` 调用 0 次）与主流 Harness 趋势，彻底退役 `list_symbols` 的 schema 与执行实现（删除 `miniagent/tools/symbols.py`），核心纯编码工具收拢至 **9 个**；按旧会话最小兼容准则，仅在 `budget.py`、`presentation.py`、`tool_groups.py` 保留历史只读展示与观察投影兼容。
19. **原生跨平台“定位—切片”工作流与 Token 感知预算升级（历史方案）**
    - 下列参数为当时的实现。0.6.28 起读取默认 48 行、1,200 估算 token，单次上限 4,000；搜索默认 20 条、约 1,500 估算 token。见[当前工具规则](tools.md)与[同题对照](goal-harness-experiment.md)。
    - 位置：`miniagent/tools/files.py`、`miniagent/tools/rg_search.py`、`miniagent/tools/search.py`、`miniagent/budget.py`、`miniagent/tools/registry.py`、`miniagent/prompts/instructions.md`、`docs/tools.md`
    - 落地：
      - `read_file` 引入基于 `token_units()` 的 CJK 感知双预算（默认 250 行 / 4,000 est_tok / 12,000 字符；显式 `limit` 放宽至 8,000 est_tok / 24,000 字符），多行文件严格按整行边界截断；长 Markdown 截断时自动附带未读区段的 `remaining_headings`（最多 20 条，跳过代码块）便于直接跳转目标章节；
      - `search_text`（`rg` 与纯 Python 引擎同步）默认 `limit` 回调至 50 并引入 3,500 est_tok / 14,000 字符双上限，截断时附带 `top_files` 命中分布摘要；
      - `budget.py:_dedup_read_file()` 保持 KV Cache 安全（绝不改写早先历史），升级为按行校验的同窗口严格子区间去重，消除未编辑文件的子区间重复读档开销；
      - `instructions.md` 与工具 Schema 轻量引导“先 `search_text` 定位行号/标题，再并行 `read_file` 区间切片”，保持 9 个核心纯编码工具不变。

## 保留的 MiniAgent 优势（改版红线）

- 保留跨平台只读代码导航（`list_directory` / `find_files` / `search_text`）与 `dispatch.py` 只读并发批处理。
- 保留临时文件原子替换（`os.replace`）、路径穿越与凭证保护、写入前统一 diff 审批及多文件预检事务。
- 保留后台长任务 / 服务进程管理与终态检查。

## 已定稿方案：文件编辑工具整合（4 → 2）

一步到位将 `create_file`、`replace_text`、`apply_patch`、`repair_patch` 收拢为 **2 个标准 JSON 工具**：

1. **`write_file(path, content)`**
   - 新建或覆盖 UTF-8 文件，自动创建缺失父目录，保留现有工作区外路径支持、保护路径检查、脱敏与写入前 diff 审批。
   - 默认允许覆盖已有文件（包括零字节空文件），覆盖走临时文件 + `os.replace` 原子提交，审批界面展示完整 unified diff（新建为 `/dev/null -> b/path`，覆盖为 `a/path -> b/path`）。
   - 彻底移除 `FILE_EXISTS` 覆写限制与 `initialize_empty=true` 特例。
2. **`edit_file(path, edits)`**
   - `edits` 为非空数组 `[{"old_text": "...", "new_text": "..."}, ...]`，单次调用支持对同一文件做 1~N 处局部替换；并在 `normalize_arguments` 兼容顶层 `{path, old_text, new_text}` 及字符串化 JSON `edits`。
   - 所有 `edits[i]` 均基于**原始文件内容**匹配；预检要求每项唯一匹配且区间互不重叠/嵌套；任一项失败则整次中止、文件零修改，并定位到 `edits[i]` 及近似行号。
   - 匹配策略采用受限安全渐进匹配：精确匹配 → LF/CRLF 统一 → 忽略行尾空白差异（仅用于定位，保持原文件编码与换行符）。
   - 全部通过后合并为一次 diff 审批、一次临时文件原子替换；同步移除 `apply_patch` / `repair_patch` 及其 Lark 语法与 `patch_id` 状态机。

### 旧会话兼容边界（最小可读与可续聊）

- **执行侧**：旧工具名不再出现在 `SCHEMAS` 和 `_specs` 中；若续聊时模型尝试调用旧名，沿用默认 `UNKNOWN_TOOL` 报错，模型改用 `write_file` / `edit_file` 继续。
- **展示与摘要侧**：`presentation.py`、`budget.py`、`history_preview.py`、`usage.py` 保留旧工具名的只读渲染、观察投影与统计识别，确保旧会话历史显示正确且可正常压缩。
- **Responses 历史回放侧**：`tool_protocol.py` 的 `replay_items()` 对存档的旧 `custom_tool_call` 保留轻量降级转换，避免恢复旧 Responses 会话时因未知 custom tool 抛异常。
