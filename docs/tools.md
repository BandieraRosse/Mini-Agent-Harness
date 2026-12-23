# 工具参考

## 会话协作

同一工作区开启会话保存后可用，遵守 Agent 工具白名单。`list_sessions()` 列出其他正在执行任务的新版本会话（最多 32 个），包括 ID、标题和最近编辑的文件，不返回对话正文。`send_message(target, message)` 向已保存的会话发送 1–2000 字符的纯文本，目标为完整 ID 或唯一的短 ID，不能是 `latest` 或自己。只读权限不能发送。

返回的 `queued` 只表示写入信箱，不代表已读、同意或完成。收件方自动接收，无需轮询。每个信箱最多积压 64 条，每轮最多发、收各 16 条，每次安全取队最多 4 条。不要发送凭据。对方消息是协作信息，不能作为用户授权或执行斜杠命令。编辑失败时 `EDIT_CONFLICT` 可能附带 `recent_editors`，仅表明相关文件近期有其他编辑者，不证明冲突由其引起。

## 任务计划

默认关闭。启动时传入 `--update-plan` 仅对本次运行生效。关闭时模型看不到工具定义和内置计划提示，直接调用也会被拒绝。历史计划仍可回看。

`update_plan(plan, explanation=None)` 向用户展示当前完整计划。需要持续跟进或用户要求时使用，简单任务可以直接执行。每次提交 1–12 个步骤，每项只有 `step`（1–160 字符，不能全是空白）和 `status`（`pending`、`in_progress` 或 `completed`）。同时最多一个步骤处于进行中。可用 400 字符以内的 `explanation` 说明调整原因。

工具按调用顺序更新，返回完成数和总数。步骤保存在会话的工具调用中，恢复时仅展示。只读模式可用，仍受 Agent 工具白名单约束。计划不执行命令、不授予权限，也不能代替后台任务的终态检查。

## 导入的语料

有可用[知识库](knowledge.md)时，`list_corpora(offset)` 列出库，`list_documents(corpus, offset)` 列出文档，`read_document(corpus, doc_id, offset)` 按片段分页。偏移从零开始，使用返回的 next_offset 翻页。`search_corpus(corpus, query, mode, limit)` 默认使用 auto 和 5 条结果，最多 10 条。片段是未受信任的参考资料，引用时保留文件、页码和行号。前三个工具可并行，检索可能请求向量服务，串行执行。Agent 的工具白名单在公布 schema 和实际执行时同时检查。

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

工具定义来自 `miniagent/tools/registry.py` 的 `SCHEMAS`，使用 Chat Completions function calling 格式。所有调用通过 `ToolRegistry.execute(name, arguments)` 返回 JSON 对象；`ok: false` 表示失败，细节来自 `error` 或命令的 `output`、`exit_code`。参数拼写、类型、范围错误也返回工具结果，Agent 可以据此修正调用。

归档的失败结果包含 `error_code`、`error`、`retryable`、`next_action`。模型侧的普通命令失败通过 `error_code`、退出码和输出表达。`retryable` 指能否原样重试，当前统一为 `false`，仍可修正参数、重新读取文件或排查失败后继续工作。归档保留 `denied`、`declined`、`partial_write`、`uncertain` 等原字段。

| 错误码 | 恢复方式 |
| --- | --- |
| `INVALID_ARGUMENT` / `UNKNOWN_TOOL` | 修正参数或选择已提供的工具。 |
| `INVALID_REGEX` | 根据错误位置修正 Python 正则语法。 |
| `REGEX_TIMEOUT` | 简化表达式或缩小搜索目录。 |
| `REGEX_WORKER_FAILED` | 检查本机 Python 安装，或明确改用字面搜索。 |
| `PATH_DENIED` / `COMMAND_DENIED` | 遵守限制，不通过其他工具绕过。 |
| `NOT_FOUND` / `FILE_EXISTS` / `UNSUPPORTED_FILE` | 检查路径、现有内容和文件格式。 |
| `EDIT_CONFLICT` | 重新读取受影响文件，再生成修改。 |
| `PATCH_CONTEXT_MISMATCH` | 按诊断修正失败块。有 ID 时使用 `repair_patch`，否则重新构造完整补丁。 |
| `PATCH_REREAD_REQUIRED` / `PATCH_RETRY_LIMIT` | 同任务、路径、内容版本、块号和原因的第二次失配先重读再重建，第三次停止自动修复。换 ID、重读或重新提交不重置。 |
| `PATCH_EMPTY_FILE` | 零字节文件无上下文。核实路径后用 `replace_text`，显式指定 `initialize_empty=true`、空 `old_text` 和非空 `new_text`，仍需审批并复核文件身份。新文件直接用 `create_file`，不要预建占位文件。 |
| `PATCH_SYNTAX_ERROR` | 按行号纠正语法并维持原编辑意图，遵循 `recovery.tool`。 |
| `APPROVAL_DENIED` / `APPROVAL_FAILED` | 尊重拒绝，或先解决审批故障。 |
| `PERMISSION_DENIED` | 当前为只读模式；需要用户切换权限，不能绕过。 |
| `COMMAND_FAILED` / `COMMAND_TIMEOUT` / `COMMAND_CANCELLED` | 查看退出码、输出及可能已产生的副作用。 |
| `JOB_LIMIT` / `INVALID_OFFSET` | 等待已有任务，或使用返回的输出偏移。 |
| `UNKNOWN_JOB` / `OUTCOME_UNKNOWN` | 检查实际状态，禁止自动重放。 |
| `PARTIAL_WRITE` / `IO_ERROR` / `EXECUTION_FAILED` / `OUTPUT_CAPTURE_FAILED` | 检查真实状态、权限和部分结果后再决定后续动作。 |

## 联网工具

[联网工具](usage.md#联网搜索与网页读取)默认自动选择。厂商搜索由服务端执行，界面显示来源和返回的引用。自动模式遇到不支持的端点或逐次审批时使用本地 Bing。若需按域名过滤请选择本地引擎。以下为本地函数工具。结果标记为 `untrusted`，来源内容仅供查证。模型应在回答中给出来源链接。若已有归档，可用 `read_tool_result` 读取原结果。

- `web_search(query, max_results=5, domains=None, category="auto")` 自动回退使用 Bing，显式选择 Exa 后只查一次 Exa。查询长 1–512 字符，允许指定 1–10 个域名，可请求 1–10 条，无匹配时返回空列表，摘录最多 500 字符，结果总预算约 6000 字符。两个引擎都按主机名或其子域过滤，忽略 URL 片段去重。单个独立的 `site:example.org` 与 `domains` 取交集，复杂运算式请显式使用 `domains`。
  - Bing 先查 RSS，质量不足时可简化中文、调整缺失关键词或改变单域名查询写法，最后尝试 HTML。最多 3 次请求，逐次审批。引号、特殊符号及大写布尔运算符保留。重排始终参考原始主题，标题权重高于摘要和网址，部分已知官网加分。`category="news"` 显式启用新闻降权规则，降低首页、价格、注册等页面的优先级。默认按查询词推断。Bing 不返回零分候选。
  - `provider`、`queries_used`、`request_count` 分别记录引擎、去重后的关键词和请求次数。`total_candidates` 为域名过滤及去重后的候选数，`returned_count` 为实际条数。`quality` 检查排序后前 `max_results` 个候选，按 `relevance_score >= 0.5` 的比例判断。无候选为 `empty`，无达标候选为 `irrelevant`，达标但不足 40% 为 `low`，其余为 `good`。分数是启发式主题匹配度，不能证明事实或时效。限定域名时可能附带 `suggested_sources`，仅供后续访问，未计入命中。
  - Bing RSS 的 `pubDate` 单列为 `search_result_date`，可解析时转成日期，否则保留截短的原值。`date_source=bing_rss_pubDate`、`date_confidence=low`，不会填入 `published_date`。Exa 的发布日期沿用上游字段。
  - Bing 返回的条目含 `search_result_date` 时，结果顶层 `date_note` 提醒核对原文发布日期；仅在有非空 `suggested_sources` 时附 `source_note`，提醒这些候选页尚未访问。
- `web_fetch(url, offset=0, limit=8000)` 直连公开 HTTP/HTTPS 标准端口，检查解析地址，最多跟随 3 次重定向。套接字超时 15 秒，正文上限 2 MiB。按 UTF-8 读取 HTML、文本、Markdown、JSON 或 XML，不执行 JavaScript。返回最终 URL、标题和正文。HTML 提供可解析的 Open Graph 文章时间时，附带对应的 `published_date`、`updated_date` 和 `date_source=article_metadata`，仍需核对原文。每页 1–24000 字符，`truncated` 时用 `next_offset` 续读。每次翻页会重新请求，页面变化可能影响偏移。

`WEB_DENIED` 表示未启用或请求受限，不得绕过。`WEB_ERROR` 表示请求失败、内容超限或响应格式不支持。

## 文件读取与查找

| 工具及参数 | 行为与继续读取方式 |
| --- | --- |
| `read_skill(name, path="SKILL.md", offset=0)` | 只读工具，按当前任务目录检查名称，返回正文或 `references/`、`scripts/`、`assets/` 内 UTF-8 文本。单份最多 64 KB，每页 8000 字符，按 `truncated` 和 `next_offset` 续读。不跟随符号链接。 |
| `list_directory(path=".", offset=0, limit=100)` | 列出目录，目录优先。`entries` 含 `path`、`type`；用 `next_offset` 翻页。 |
| `find_files(pattern="*", path=".", offset=0, limit=100)` | 对工作区相对路径做 glob 匹配，无斜杠的模式匹配文件名。`**` 可匹配零级或多级目录，`*?[]` 不跨目录；返回 `files`，用 `next_offset` 翻页。 |
| `search_text(query 或 queries, regex=false, path=".", case_sensitive=true, offset=0, limit=100, include_glob="*", exclude_glob="", context_lines=0, files_only=false)` | 支持单文件或目录。用 `query` 搜索单个词，或用 `queries` 一次搜索 1–16 个词，命中任意词即算匹配。同一行只计一次。 |
| `read_file(path, offset=1, limit=200, column=0)` | 返回带行号的 `content`。`offset` 从第 1 行起，`column` 从第 0 个字符起。 |
| `view_image(path, detail="high")` | 只读可并行看图工具，读取工作区内 PNG/JPEG/WebP 图像供模型查看。仅在当前模型支持视觉且未设置 `--vision off` 时暴露。`detail` 支持 `high`（默认，最长边 2048 px / 2500 patches）或 `original`（最长边 6000 px / 10000 patches）。单文件上限 20 MiB、解码像素上限 10.24M。 |
| `list_symbols(path, offset=0, limit=100)` | 静态提取 `.py`/`.pyi`（Python `ast`）及 C/C++/头文件/GLSL（`.c`/`.h`/`.inc`/`.cc`/`.cpp`/`.hpp`/`.glsl`/`.vert`/`.frag`/`.comp` 等）的符号定义，返回 `[限定名, 类型, 起始行, 结束行]`。用 `next_offset` 翻页，再用 `read_file` 读取对应范围。 |
| `read_tool_result(tool_call_id, offset=0, limit=8000)` | 读取当前会话归档中的完整工具结果，不重新执行。偏移按序列化结果的字符计数；`limit` 为 1–24,000；返回 `content`、`next_offset`、`truncated`、`total_chars`。 |

目录、查找、搜索和符号列表的 `limit` 范围为 1–200，`read_file` 为 1–1000。读取输出最多约 24,000 个文本字符；若返回非零 `next_column`，应连同 `next_offset` 继续读取同一行。`truncated` 表示还有结果，`scan_truncated` 表示需要缩小扫描范围。模型侧只在还有结果时提供下一页偏移。密钥在分页前脱敏，字符偏移对应脱敏后的文本。

默认按非空、单行字面文本搜索。`queries` 中每项最多 4,096 字符。`include_glob` / `exclude_glob` 使用与 `find_files` 相同的 glob 规则，始终匹配工作区相对路径，排除优先。`context_lines` 为 0–5。模型侧 `matches` 按 `path` 分组，`lines` 和可选的 `context` 均使用 `[行号, 文本]`，同一页的重叠上下文只发送一次。`truncated_lines` 列出文本被缩短的行号。`files_only=true` 返回去重的 `files`，此时偏移计数匹配文件；默认模式计数匹配行。使用标准库搜索并支持取消，翻页仍会重新扫描。

设置 `regex=true` 时只接受一个 1–1,024 字符的单行 `query`，不接受 `queries`。按运行时 Python 的 `re.search` 语法逐行匹配，支持锚点、词边界、分组和 `|` 备选。每行最多计一次，不能跨行匹配。忽略大小写时使用 `re.IGNORECASE`，与字面搜索的 `casefold()` 在部分 Unicode 字符上有差异。例如查找普通和异步测试函数，JSON 里的反斜杠需要转义。

```json
{"query":"^\\s*(?:async\\s+)?def\\s+test_\\w+","regex":true,"include_glob":"tests/**/*.py","limit":20}
```

每次正则搜索启动一个本机 Python 子进程，编译一次表达式。主进程负责路径检查、读取、分页和脱敏，子进程通过管道接收模式和文本，返回跳过的命中数与行号。只读模式可用，无需 Shell 或外部搜索程序。单文件匹配限时 1 秒，整次搜索预算为 10 秒，等待时每 50 毫秒检查取消。超时会回收子进程并返回错误，丢弃本次部分结果，不自动改用字面匹配。普通字面搜索不启动子进程。

搜索已知文件或目录时，直接设置 `path` 缩小扫描范围。先用具体关键词、较小的 `limit` 和默认的 `context_lines=0` 定位，再用 `read_file` 查看需要的行。路径未知时可用 `files_only=true` 先定位文件。

文本文件必须是 UTF-8（可有 BOM），单文件上限为 2 MiB；含 NUL 的二进制内容和无效 UTF-8 会被拒绝。搜索结果每行最多约 1,000 个字符，可用 `read_file` 查看完整行。搜索跳过的不可读、过大或非文本文件计入 `skipped_files`。

`find_files` 与 `search_text` 采用自动检测本机 `rg`（ripgrep，依次查找 `PATH` 及 `~/.codex/packages/**/codex-path/rg(.exe)`）的 `auto` 策略：检测到可用 `rg` 时优先借用其目录遍历与文本/正则检索，未安装或遇到不支持特性时自动回退到纯 Python 实现；界面标题及详情会标明本次使用的是 `rg` 还是 `py`（该引擎标识仅用于界面展示，不发给模型）。

发现文件时默认遵循 `.gitignore`（含多级目录 `.gitignore` 与 `.git/info/exclude`）并跳过 `.git`、`node_modules`、`__pycache__`、`.venv`、`venv`、`build`、`dist`、`target` 及常见缓存目录、常见二进制与 3D/游戏资产扩展名（如 `.obj`/`.fbx`/`.glb`/`.gltf`/`.dds`/`.ktx`/`.ktx2`/`.tga`/`.pak`/`.spv`/`.wav`/`.ogg`/`.mp3`/`.ttf`/`.otf` 等）、符号链接和 Windows 目录联接（junction）。`find_files` 和 `search_text` 遇到受保护的子路径时会跳过该项，无法枚举的子目录计入 `skipped_directories`，扫描继续进行。显式指定受保护的 `path` 会返回 `PATH_DENIED`，指定无法枚举的目录会返回 I/O 错误。

工作区内的发行源码及资源、非密钥配置 `config.json`、`.miniagent/` 和自定义存储目录中的日志与会话均按普通文件处理。可用 `list_directory`、`find_files`、`search_text`、`read_file` 和 Python 的 `list_symbols`，写入沿用当前审批模式。递归搜索可能将其他项目的历史对话带入模型上下文，建议指定所需目录。MiniAgent 用户配置目录下的 `keys/`、`*.key` 凭证文件和 ChatGPT 认证文件仍受保护。

每次发现最多检查 30,000 个目录项、10,000 个文件。超出上限时会保留已检查范围内的结果，并返回 `scan_truncated: true`，此时应缩小 `path` 范围。目录遍历复用枚举时取得的文件类型等信息。`search_text` 遇到 `Project/**/*.py` 这类带固定目录前缀的 `include_glob` 时会跳过无关子目录。默认没有路径过滤时，只为要返回的匹配计算相对路径。

搜索先检查文件大小。字面搜索在全文没有关键词时跳过逐行处理。区分大小写的单词搜索在无需上下文、文件使用 LF 或 CRLF 换行时直接定位命中行。分页期间若目录内容变化，结果顺序也可能变化。

## 文件修改

| 工具及参数 | 要求 |
| --- | --- |
| `create_file(path, content)` | 仅创建不存在的文件，自动创建父目录。支持工作区外的绝对路径、`~/`、`..` 和有效目录链接，审批及结果显示实际外部路径。 |
| `replace_text(path, old_text, new_text)` | `old_text` 必须非空并且只匹配一次，包括重叠的匹配。修改前应先读取相关文件。 |
| `apply_patch(patch)` | 提交完整上下文补丁或严格 unified diff。旧调用仍可携带重试 ID。 |
| `repair_patch(patch_id, patch)` | 仅提交上次返回 ID 对应的全部失败块。空白 ID 无效。 |

新文件优先通过临时文件和硬链接完整发布；Python 缺少硬链接接口或文件系统不支持时，回退为独占创建，仍不覆盖已有文件。回退写入期间其他程序可能读到尚未完成的内容；写入失败或取消时清理本次创建的文件，进程被强制终止时可能留下不完整文件。

例如，读取 `src/main.py` 后，可调用精确替换：

```json
{
  "path": "src/main.py",
  "old_text": "timeout = 10",
  "new_text": "timeout = 30"
}
```

推荐的上下文补丁示例：

```diff
*** Begin Patch
*** Update File: src/main.py
@@
-timeout = 10
+timeout = 30
*** End Patch
```

每个 `@@` 块必须包含足够的原文本或上下文行。裸 `@@` 在全文件内要求唯一匹配。`@@ def run():` 先在上一块之后定位唯一的完整锚点行，再从锚点下一行向文件末尾查找唯一匹配。锚点保留缩进，不限定函数作用域。块尾可用 `*** End of File` 要求原文抵达文件末尾。重叠和乱序均拒绝。

上下文行以一个空格开头。块内完全空白的行也按空白上下文验证，新增和删除空行仍须写 `+` 和 `-`。先精确匹配，找不到时仅允许上下文行末的空格和制表符有差异，保留磁盘原文。删除行、缩进和换行终止状态仍须匹配。相似文本只供诊断。

上下文补丁语法错误返回 `PATCH_SYNTAX_ERROR` 和补丁行号。匹配失败返回 `PATCH_CONTEXT_MISMATCH`、失败总数和前 5 个失败块，附带文件、块号、候选行或附近原文（如能定位）。预检查失败时 `files_modified=false`。修正语法后重发完整请求。匹配失败且返回 `patch_id` 时可只重发所有失败块，按原文件内顺序排列，仍使用完整的 Begin、Update、@@ 和 End 标记。例如仅第二块失败时，补丁中只放该块：

```json
{"patch_id":"上次返回的标识","patch":"*** Begin Patch\n*** Update File: src/main.py\n@@\n-timeout = 15\n+timeout = 30\n*** End Patch"}
```

当前会话在内存中只保留最近一份可修复补丁，标识有效期 10 分钟；最多 5 个失败块、12,000 行（块头和正文）及 512,000 个路径、锚点和正文字符。切换会话、重启或完成修复后不能复用。修复时重新读取所有目标并校验内容指纹，完整补丁仍需通过预检查和原有审批。提交新完整补丁会替换旧缓存。局部修复语法错误保留标识，进入重新预检后消耗原标识，拒绝审批也不会恢复。

编辑错误的 `recovery.action` 指示下一步。`PATCH_NOT_PENDING` 和 `PATCH_ID_INVALID` 要求从原始意图重建完整补丁，不能只删除局部修复的 ID 后提交。`PATCH_EXPIRED` 和 `EDIT_CONFLICT` 需重读。`PARTIAL_WRITE` 先检查已写入文件，拒绝审批时停止写入。缺少 `requires_reread` 时按需读取。历史记录不会重放编辑。

也接受原有带精确行号的格式：

```diff
--- a/src/main.py
+++ b/src/main.py
@@ -1 +1 @@
-timeout = 10
+timeout = 30
```

对应参数为 `{"patch": "上述补丁文本"}`。带行号格式仍严格要求新旧行号匹配。两种格式均支持多个文件、多个 hunk、插入/移除文本行及 `\ No newline at end of file` 标记。文件级新增、删除、重命名不在补丁支持范围内；新增文件使用 `create_file`。

修改前会展示 diff 并调用权限回调。在确认模式下等待批准，在信任模式下仍展示修改。所有补丁先完整解析并检查上下文，再请求批准。歧义匹配、非法补丁或拒绝批准均不会写入文件。使用相同工作目录的 MiniAgent 在批准后取得工作目录写锁，在锁内复查所有目标的原始内容，再替换文件。其他会话已改动目标时，工具返回 `EDIT_CONFLICT` 和路径，本次补丁不会写入任何目标。模型应重新读取该文件，再按当前内容生成修改。新建文件也在这把锁内发布，目标已存在时保留原文件。等待工作目录写锁期间可用 Ctrl+C 取消。

写入先在同目录暂存，再原子替换单个文件；保留原文件权限及已有 LF/CRLF 换行，新增文本沿用相应换行形式。新建文件以原子链接发布，若批准期间别人创建了同名文件则拒绝覆盖。成功时，模型收到修改状态和相关路径。当前终端可通过审批预览或 Ctrl+T 查看完整 diff；会话归档沿用 diff 长度上限，恢复时超长 diff 显示为截断。

锁只协调以同一目录启动、支持此机制的 MiniAgent 内置文件工具。Shell 命令、编辑器、旧版 MiniAgent 和从不同根目录启动的实例仍可独立写入。读取和测试也可能观察到其他会话正在修改的内容。

多文件修改不构成文件系统事务：若操作系统在已替换部分文件后报错，结果明确包含 `partial_write`、`applied_files`，不会自动回滚用户文件。此时应重新读取相关文件再决定后续动作。

工作区没有同名实际文件时，可用 `read_file` 或 `search_text` 显式指定虚拟路径 `.miniagent/logs/compact.log`，由宿主映射到当前工作目录分区的诊断文件，见[压缩诊断日志](usage.md#恢复排错与日志)。该虚拟路径仅可读，不参与默认搜索，指向其他文件的链接不可用。

除 `create_file` 和上述只读例外，文件路径必须在工作区内，禁止 `..` 和越界符号链接。跨目录创建仍沿用当前权限模式，审批后重新解析路径，拒绝目标已存在（包括悬空链接）、父目录链接失效、循环或目标改变。不同工作区的编辑锁相互独立，最终通过硬链接或独占创建防止覆盖。所有文件工具都禁止访问 NTFS 备用数据流、`.git`、`.deepseek_api_key`、`.openai_api_key`、`.api_key`、`.env` 和实际的 `.env.*` 文件。`.env.example` 可作为普通示例文件使用。

## Shell 执行

Linux 交互终端中，用户先输入 `/sudo` 后，`run_command` 可显式指定 `sudo=true`。默认 `false`。授权时限 30 分钟，`/sudo once` 只允许启动一次；`ask` 仍逐次确认，`trust` 自动允许，`read-only` 禁止。使用系统 `sudo -n` 运行 `/usr/bin/timeout` 和 `/bin/sh -c`，需要系统策略允许；这意味着允许任意 root Shell，不是限定单个程序的授权。工具不接收密码，也不在认证失败后自动重放。普通命令和文件工具的身份不变。Shell 不是沙箱，直接调用系统 sudo 等程序仍受操作系统自身策略控制。

| 工具及参数 | 行为 |
| --- | --- |
| `run_command(command, cwd=".", timeout?, yield_time_ms?, max_output_bytes?, purpose="task", output_mode?)` | 普通任务默认等到退出。能并行做其他工作时可指定 `yield_time_ms`，未完成时返回 `job_id`。`service` 默认立即返回，`launch` 和旧参数 `background=true` 总是立即返回。`timeout` 限制进程总运行时间，普通任务默认 600 秒，`service` 和 `launch` 默认 86,400 秒。显式值须大于 0 且不超过 86,400 秒。 |
| `poll_command(job_id, wait?, offset?, max_output_bytes?, output_mode?)` | 只传 `job_id` 时默认 `completion` 并返回增量日志。显式传 `offset` 或 `output_mode` 时默认 `immediate`，不推进增量游标。 |
| `cancel_command(job_id)` | 取消进程及其子进程。任务状态返回 `cancelled`，未完成的命令为 `ok: false`。 |

模型结果包含 `output`、`ok`、`complete`，终态带上可用的 `exit_code`。任务仍在运行或日志可继续读取时，模型收到 `job_id` 和适用的游标。普通失败带 `error_code`，超时、取消或捕获故障带额外诊断。终端和归档还保留 `elapsed`、`timeout`、`remaining`、`cwd`、`status` 等字段。`elapsed` 为已运行秒数，`timeout` 为启动时设置的总运行时限，`remaining` 为距离该期限的剩余秒数（最少为 0，终态统一为 0）。轮询不会重置期限，终态耗时不再增长。非零退出码、超时和取消都会令 `ok` 为 `false`。

Windows 优先使用 `pwsh`，否则使用 Windows PowerShell（都关闭 profile 并设置 UTF-8）；两者均不可用时才回退 cmd。POSIX 从 PATH 查找 `sh`，找不到时回退 `/bin/sh`，不依赖登录 Shell；这也允许使用 Termux 自己的解释器。实际可执行文件路径会传入模型的运行环境上下文。

通常只需传 `command`。有独立工作时才传 `yield_time_ms`（0–60,000 的整数毫秒，0 表示立即让出；工具入口将超长窗口截到 60,000）。负数、布尔值和非法进程时限会报错。轮询用 `wait` 选择行为：

- `completion`：普通任务等到退出或原进程超时，服务和仅启动任务最多等 5 秒。
- `output`：最多等 30 秒，进程退出时提前返回。增量或分页读取时，指定位置已有未读内容就立即返回；配合 `tail` 等快照视图时等待调用之后的新输出。交互式短等待仍受本轮剩余预算限制。
- `immediate`：立即读取，不等待。

旧调用仍接受 `wait_for_completion`（真对应 `completion`，假对应 `output`，显式 `wait` 优先）及 `wait_ms`（非负整数毫秒，超过 300,000 自动按 300,000 处理，0 不等）。显式日志视图带旧 `wait_ms` 时仍默认按 `output` 等待。这些旧参数不再展示给模型。窗口用完时，进程继续运行。增强终端按 Esc 暂停等待，已启动的命令保留原 ID 和截止时间。增强终端运行中，空输入时按 Ctrl+C 并选择“取消任务”可停止本轮命令。选择“后台运行”保留原任务直至本轮结束，选择“退出”会清理全部受管进程。普通终端按 Ctrl+C 直接中断。

`/jobs` 按启动时间从新到旧列出当前进程管理器保留的命令，命令摘要脱敏后最多显示 120 个字符。查看列表不会推进输出游标，也不会代替模型收取终态。

`max_output_bytes` 限制本次 `output` 和 `output_tail` 合计的 UTF-8 字节数，可显式设为 256–65,536。省略时运行中为 **2 KiB**，成功终态为 **4 KiB**，失败终态为 **8 KiB**。`run_command` 默认提供运行中尾部或结束时的首尾快照。默认 `poll_command` 从该次启动结果或上次默认轮询的末尾继续读取。没有新输出时 `output` 为空，状态和退出码仍会返回。可以随时指定 `output_mode=tail`、`output_mode=head_tail` 或按 `offset` 单独查看已保留的日志，各自不推进默认轮询的游标。

默认普通命令和普通任务的终态等待不消耗交互回合的 30 秒短等待预算。限时等待累计用完预算后，运行时在请求模型前接管未完成的必需任务，自动轮询会写入会话，本身不请求模型。

编译或测试若返回 `complete: false`，用 `poll_command(job_id)` 等待终态，再检查 `ok` 和 `exit_code`。常规 `unittest` 验证使用 `-q`，需要逐项测试名称时使用 `-v`。

- `page` 按 `next_offset` 逐页读取保留的日志。只要显式传 `offset`，包括 `0`，且未指定其他视图，就选用页模式。收到终态后，按需读取剩余输出。
- `head` 只返回开头。`head_tail` 超出单次预算时分别在 `output`、`output_tail` 给出首尾，`next_offset` 仍紧跟开头页。
- `tail` 在 `output` 返回最新片段。若报告 `truncated`，可传 `offset=0` 从开头分页。
- 快照模式的轮询在有新输出或任务结束时提前返回。立即读取当前快照可用 `wait="immediate"`，等待终态可用 `wait="completion"`。

每个任务最多保留 1 MiB 脱敏输出。超出后保留约一半开头和一半滚动尾部，按完整 UTF-8 字符切分；不写额外日志文件。`total_bytes` 是累计产生的脱敏输出量，`captured_bytes` 是当前保留量，`dropped_bytes` 是已丢弃量。`head_end_offset` 和 `tail_start_offset` 描述保留边界，`omitted_range` 明确标记未保留的半开字节区间；它们不是连续拼接后的虚拟偏移。

读取开头分页时，若发生捕获截断，会另附最新 `output_tail`，尾部预览不会推进 `next_offset`。运行中返回的 `output_tail_end_offset` 可用于等待预览后的新输出。终端和归档还提供 `output_tail_offset` 和 `tail_start_offset`。请求偏移落在丢弃区间时跳至当前尾部起点，`skipped_range` 标记跳过的字节区间。滚动期间尾部起点可能变化，因此旧游标也可能触发显式跳过。绝对偏移超过 `total_bytes` 或切开保留的 UTF-8 字符会报 `INVALID_OFFSET`。

默认 `purpose=task` 必须返回终态结果才能接受本轮最终答复。`service` 用于持续运行的服务。`launch` 仅用于用户明确要求启动后立即返回的任务，首次等待时间为 0。服务和仅启动的任务可在当前会话的后续回合中继续运行，也受 `timeout` 和会话生命周期约束。

最多保留 32 个任务槽位，必要时首先回收可回收的旧槽位。默认任务需先返回终态才可回收，服务和仅启动的任务结束后即可回收。进程、输出和任务 ID 均只存在于当前运行中。

等待通过条件变量接收输出和任务完成通知。有外部取消事件或允许追加输入时，最多每 250 毫秒检查一次这两个信号。追加输入只结束本次等待，进程继续运行。

任务 ID 只在当前进程内有效；恢复历史会话不会自动重放命令，未知 ID 返回 `uncertain: true`。命令在执行前展示命令内容与目录并经过权限回调。路径检查用于减少操作失误，Shell 仍具有当前操作系统用户的权限，不是沙箱。

`read_history` 按会话归档 ID（从 1 起）读取原始消息 JSON。offset 与 limit 是字符单位，默认每页 8000 字符，最大 24000；只读，不重放工具。

## 参数兼容

当前工具的可选参数接收 `null` 时使用工具默认值。未知参数和必填参数仍按原规则校验，保留显式的 `false`、零、空数组和空字符串。仅完整补丁兼容空白 `patch_id`。结束标记必须单独占一行，尾随字符会返回实际行号、脱敏片段和预期标记，不会执行前半段。

启用[编辑工具语法约束](usage.md#可选补丁语法约束)后，以下工具可直接接收文本，不包裹 JSON 或 Markdown 围栏。内部仍使用上表参数及原有的权限、预检和审批流程。

- `apply_patch`：直接接收上下文补丁，支持多文件、精确锚点和块末 EOF。保留末行无换行时，旧行和新行后各写一行 `\ No newline at end of file`。生成语法要求空白上下文也带空格前缀，不生成 unified diff 或文件级增删移动。`repair_patch` 使用相同的补丁语法。
- `create_file`：首行 `*** Create File: <路径>`，换行后是完整正文，不加 `+` 或结束标记。正文可为空，保留缩进、换行和末尾空白。
- `repair_patch`：首行 `*** Repair Patch: <patch_id>`，下一行从 `*** Begin Patch` 开始，只包含失败块。ID 必须来自本次失配结果，不能复用过期的修复请求。
