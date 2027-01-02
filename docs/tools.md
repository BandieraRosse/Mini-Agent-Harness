# 工具参考

## 会话协作

开启会话保存后可用，范围为当前用户同一 MiniAgent 数据目录内已登记的工作区，遵守 Agent 工具白名单与权限模式；允许使用的协作工具从会话首轮起即固定暴露在工具前缀中，不在会话中途动态增删以保持 KV 缓存稳定。`list_sessions()` 列出其他正在执行任务的会话（当前工作区优先，最多 32 个），包括 ID、标题、工作目录和最近编辑的文件；不列出等待用户输入的空闲会话，不返回对话正文。`send_message(target, message)` 向已保存的会话发送 1–2000 字符的纯文本，目标可为完整 ID、完整 ID 的唯一前缀或最后一段随机串的唯一前缀。短 ID 在各工作区的两种前缀中合并匹配，命中多个会话时拒绝发送。不能是 `latest` 或自己。只读权限不能发送。

该工具仅用于工作会话之间的协作交流：返回的 `queued` 只表示写入信箱，不代表已读、同意或完成，也不会唤醒空闲或已停止的目标会话（目标会话在运行中的安全点或下次启动新任务时接收，无需轮询）。每个信箱最多积压 64 条，每轮内按最近 10 分钟分别限制发送和接收，各最多 16 条（所有目标合计）。发送超限时本条未投递，错误会提示还需等待的秒数；接收超限时消息留在信箱，额度恢复后在安全点继续接收，每次最多 4 条。不要发送凭据。对方消息仅作协作信息，不能传递用户授权或执行斜杠命令。编辑失败时 `EDIT_CONFLICT` 可能附带 `recent_editors`，仅表明相关文件近期有其他编辑者，不证明冲突由其引起。

## 目标验收

[目标模式](usage.md#目标模式)使用无工具的收尾复核，不增加工具或权限。旧版 `update_goal` 已退役，历史调用可查看，新调用返回 `UNKNOWN_TOOL`。要求运行的测试直接写在目标正文中，仍需遵守命令审批和必需作业观察规则。

## 任务计划

默认关闭。启动时传入 `--update-plan` 仅对本次运行生效。关闭时模型看不到工具定义和内置计划提示，直接调用也会被拒绝。历史计划仍可回看。

`update_plan(plan, explanation=None)` 向用户展示当前完整计划。需要持续跟进或用户要求时使用，简单任务可以直接执行。每次提交 1–12 个步骤，每项只有 `step`（1–160 字符，不能全是空白）和 `status`（`pending`、`in_progress` 或 `completed`）。同时最多一个步骤处于进行中。可用 400 字符以内的 `explanation` 说明调整原因。

工具按调用顺序更新，返回完成数和总数。步骤保存在会话的工具调用中，恢复时仅展示。只读模式可用，仍受 Agent 工具白名单约束。计划不执行命令、不授予权限，也不能代替后台任务的终态检查。

## 导入的语料

默认不加载语料工具的定义和执行代码，历史统计仍识别这些工具名。仅当以 `--enable-rag`（或 `MINIAGENT_ENABLE_RAG=1`）启用且工作区存在可用[知识库](knowledge.md)时才暴露：`list_corpora(offset)` 列出库，`list_documents(corpus, offset)` 列出文档，`read_document(corpus, doc_id, offset)` 按片段分页。偏移从零开始，使用返回的 next_offset 翻页。`search_corpus(corpus, query, mode, limit)` 默认使用 auto 和 5 条结果，最多 10 条。片段是未受信任的参考资料，引用时保留文件、页码和行号。前三个工具可并行，检索可能请求向量服务，串行执行。Agent 的工具白名单在公布 schema 和实际执行时同时检查。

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
| `EDIT_CONFLICT` | 检查失败的 `edit_index`、候选行号或附近原文，重新读取受影响文件后再生成修改。 |
| `APPROVAL_DENIED` / `APPROVAL_FAILED` | 尊重拒绝，或先解决审批故障。 |
| `PERMISSION_DENIED` | 当前为只读模式；需要用户切换权限，不能绕过。 |
| `COMMAND_FAILED` / `COMMAND_TIMEOUT` / `COMMAND_CANCELLED` | 查看退出码、输出及可能已产生的副作用。 |
| `JOB_LIMIT` / `INVALID_OFFSET` | 等待已有任务，或使用返回的输出偏移。 |
| `UNKNOWN_JOB` / `OUTCOME_UNKNOWN` | 检查实际状态，禁止自动重放。 |
| `PARTIAL_WRITE` / `IO_ERROR` / `EXECUTION_FAILED` / `OUTPUT_CAPTURE_FAILED` | 检查真实状态、权限和部分结果后再决定后续动作。 |

## 联网工具

[联网工具](usage.md#联网搜索与网页读取)默认自动选择。厂商搜索由服务端执行，界面显示来源和返回的引用。自动模式遇到不支持的端点或逐次审批时使用本地 Bing。若需按域名过滤请选择本地引擎。以下为本地函数工具。结果标记为 `untrusted`，来源内容仅供查证。模型应在回答中给出来源链接。若已有归档，可用 `read_tool_result` 读取原结果。

- `web_search(query, max_results=5, domains=None, category="auto")` 自动回退使用 Bing，显式选择 Exa 后只查一次 Exa。查询长 1–512 字符，允许指定 1–10 个域名，可请求 1–10 条，无匹配时返回空列表，摘录最多 500 字符，结果总预算约 6000 字符。两个引擎都按主机名或其子域过滤，忽略 URL 片段去重。单个独立的 `site:example.org` 与 `domains` 取交集，复杂运算式请显式使用 `domains`。
  - Bing 先查 RSS，质量不足时可简化中文、调整缺失关键词或改变单域名查询写法，最后尝试 HTML。最多 3 次请求，逐次审批，重定向也占用次数。只跟随 `bing.com`、`www.bing.com`、`cn.bing.com` 的标准 HTTPS `/search` 重定向，继续执行域名筛选。引号、特殊符号及大写布尔运算符保留。重排始终参考原始主题，标题权重高于摘要和网址，部分已知官网加分。`category="news"` 显式启用新闻降权规则，降低首页、价格、注册等页面的优先级。默认按查询词推断。Bing 不返回零分候选。
  - `provider` 标识引擎，`queries_used` 是去重后的词表。`request_count` 统计引擎层请求次数（不展开代理连接重试），`query_count` 为 Bing/Exa 不重复的查询数或 Google 返回的检索词条数。`provider_ms` 含审批等待；Google 自动回退时，`prior_search` 单列先前尝试，不混入 Bing 的请求数和用时。
  - Google 独立检索只发一次客户端请求。`summary_available`、`sources_available` 分别表示是否返回摘要、来源。`source_relevance` 单独评分，只有域名标题时为 `unknown`。有摘要时 `quality` 采用摘要的主题匹配分数 `summary_relevance`（≥0.5 为 `good`、正数但不足 0.5 为 `low`、零为 `irrelevant`），没有摘要时采用来源评分。指定域名却没有合规来源时，不返回该摘要。
  - Bing/Exa 的 `total_candidates` 为域名过滤及去重后的候选数，`returned_count` 为实际条数。`quality` 检查排序后前 `max_results` 个候选，按 `relevance_score >= 0.5` 的比例判断。无候选为 `empty`，无达标候选为 `irrelevant`，达标但不足 40% 为 `low`，其余为 `good`。分数是启发式主题匹配度，不能证明事实或时效。限定域名时可能附带 `suggested_sources`，仅供后续访问，未计入命中。
  - Bing RSS 的 `pubDate` 单列为 `search_result_date`，可解析时转成日期，否则保留截短的原值。`date_source=bing_rss_pubDate`、`date_confidence=low`，不会填入 `published_date`。Exa 的发布日期沿用上游字段。
  - Bing 返回的条目含 `search_result_date` 时，结果顶层 `date_note` 提醒核对原文发布日期；仅在有非空 `suggested_sources` 时附 `source_note`，提醒这些候选页尚未访问。

### web_fetch 代理、内容与分页

`web_fetch(url, offset=0, limit=8000)` 访问公开 HTTP/HTTPS 标准端口，拒绝本机、私网等非公网目标，最多跟随 3 次重定向。默认遵循环境与系统 HTTP(S) 代理及 `NO_PROXY` / 系统旁路规则；未配置代理、命中旁路或代理连接/转发失败时自动回退直连（本地 `web_search` 的 Bing/Exa 请求沿用相同策略，其中 Exa `POST` 仅在发送前建连失败时回退，不重复提交）。代理建连限时 8 秒，单次请求超时 15 秒，正文上限 2 MiB。

按 UTF-8 读取 HTML、文本、Markdown、JSON 或 XML，不执行 JavaScript。返回最终 URL、标题和正文。HTML 提供可解析的 Open Graph 文章时间时，附带对应的 `published_date`、`updated_date` 和 `date_source=article_metadata`，仍需核对原文。每页 1–24000 字符，`truncated` 时用 `next_offset` 续读。每次翻页会重新请求，页面变化可能影响偏移。

`WEB_DENIED` 表示未启用或请求受限，不得绕过。`WEB_ERROR` 表示请求失败、内容超限或响应格式不支持。

## 文件读取与查找

| 工具及参数 | 行为与继续读取方式 |
| --- | --- |
| `read_skill(name, path="SKILL.md", offset=0)` | 按当前任务的可用范围读取正文或 `references/`、`scripts/`、`assets/`、`templates/` 内 UTF-8 文本。单份最多 64,000 字节，每页 8000 字符，按 `truncated` 和 `next_offset` 续读。正文首页另附 `resources`，只列相对路径，最多 32 条、合计 2048 字符，扫描预算 256 项。超限或扫描不完整时 `resources_truncated` 为真，不影响按已知路径读取。跳过隐藏项、受保护路径和符号链接。 |
| `list_directory(path=".", offset=0, limit=100)` | 列出目录，目录优先。`entries` 含 `path`、`type`；用 `next_offset` 翻页。 |
| `find_files(pattern="*", path=".", offset=0, limit=100)` | 对工作区内（或外部搜索根目录内）相对路径做 glob 匹配，无斜杠的模式匹配文件名。`**` 可匹配零级或多级目录，`*?[]` 不跨目录；返回 `files`（工作区外返回实际路径），用 `next_offset` 翻页。 |
| `search_text(query 或 queries, regex=false, path=".", case_sensitive=true, offset=0, limit=20, include_glob="*", exclude_glob="", context_lines=0, files_only=false)` | 支持单文件或目录（含工作区外绝对路径、`~/` 与 `..`）。用 `query` 搜索单个词，或用 `queries` 一次搜索 1–16 个词，命中任意词即算匹配。同一行只计一次；截断时可能附带本页 `top_files` 命中分布。 |
| `read_file(path, offset=1, limit=48, column=0, max_tokens=1200)` | 返回带行号的 `content`（支持绝对路径、`~/` 与 `..`）。`offset` 从第 1 行起，`column` 从第 0 个字符起；按行数与估算 token 预算双上限分页，长 Markdown 截断时有余量才附带 `remaining_headings`。 |
| `listen_audio(path, start_seconds=0, duration_seconds=...)` | 支持音频的 Responses 路由提供，只读可并行。PCM WAV 支持从指定秒数开始，默认到结尾；指定长度为 0.1–1200 秒。MP3 仅整段。返回片段最多 4 MiB、20 分钟，只归档片段，遵循文件路径保护。附带的是音频而非听写文本；工具详情显示采样率、声道和估算用量。 |
| `view_image(path, detail="high")` | 只读可并行看图工具，读取本地 PNG/JPEG/WebP 图像（支持绝对路径、`~/` 与 `..`）供模型查看。仅在当前模型支持视觉且未设置 `--vision off` 时暴露。`detail` 支持 `high`（默认，最长边 2048 px / 2500 patches）或 `original`（最长边 6000 px / 10000 patches）。单文件上限 20 MiB、解码像素上限 10.24M。 |
| `read_tool_result(tool_call_id, offset=0, limit=8000)` | 读取当前会话归档中的完整工具结果，不重新执行（有会话且白名单允许时固定暴露 schema，避免中途截断破坏前缀缓存）。偏移按序列化结果的字符计数；`limit` 为 1–24,000；返回 `content`、`next_offset`、`truncated`、`total_chars`。 |

### 媒体读取与本次附带

`ok: true` 表示工具成功读取并保存了快照。每次组装模型请求时另加 `media_status`：`attached` 表示本次携带媒体，不代表模型已理解；`previously_attached`（`reason: previously_sent`）表示此前已附带、本次仅保留文字，不是读取失败；`omitted` 表示本次省略，查看 `reason` 和 `next_action`。同批重复观察可按 `attached_to` 找到实际携带媒体的调用 ID。`media_status` 不写入历史，`read_tool_result` 只回读文字。选取规则见[图片与请求预算](architecture.md#图片与请求预算)。

MiniAgent 的多模态能力尚未完全成熟。内置指令要求仅针对具体问题少量调用 `view_image` 或 `listen_audio`，每次只看一张图或听一段音频，立即记录观察结果，避免批量处理、反复检查和不必要的读取。

底层仍支持只读并行，以下是既有附带规则，不是批量调用建议。连续几批只调用 `view_image` 时，优先发送新图，剩余预算可带上前两批中上次仍附带的图片，合计最多 12 张。用户追加消息、混用或切换工具会结束连续比较。转入其他工作前应记录观察结果。`listen_audio` 片段仍只随下一次工作请求发送。工作回复在本地记录本次附带的工具媒体调用 ID。`history_only` 表示没有发送记录，`auxiliary_request` 表示压缩或目标复核不带图片或音频。确需复查时只重读缺失部分。

PCM WAV 返回 `bit_depth`、`source_duration_seconds` 和单段上限 `max_clip_seconds`。以实际 `start_seconds`、`duration_seconds` 为准；`end_of_file` 为假时用 `next_start_seconds` 继续，读完后它为 `null`。超过单段限制返回 `MEDIA_TOO_LARGE`，可按提示设置 `duration_seconds`。MP3 只读整段。图片超限会给出字节和像素上限。需要剪辑、转码或缩图时用项目脚本或经审批的命令，媒体工具不会执行外部程序。

### read_file 预算、分页与长行偏移

各次调用独立分页，并行调用不共享整轮额度。以下 token 均为本地估算，不是服务端分词或账单。

- 列目录和查找文件的 `limit` 默认为 100（1–200），输出上限约 24,000 字符。
- `search_text` 每页默认 20 条（1–200），超出上限的 `limit` 与 `context_lines` 自动钳制。命中和上下文合计约 1,500 token，`files_only` 约 3,500，另限 14,000 字符。至少保留首项以推进分页。多文件或高频单文件截断时，`top_files` 最多列 8 个路径，摘要超过约 200 token 时省略。
- `read_file` 每页默认 48 行（1–2000）。`max_tokens` 控制正文（默认 1,200，范围 128–4,000），字符上限为该值的三倍。调大行数不会放宽预算。另为路径和元数据预留空间，并对密集标识符、短行、编码串等做第二次保守估算，可能提前分页。Markdown 按整行截断时，剩余标题最多列 20 条，跳过代码块，最多使用约 200 token 且不超过剩余额度。

若返回非零 `next_column`，应连同 `next_offset` 继续读取同一行。`truncated` 表示还有结果，`scan_truncated` 表示需要缩小扫描范围。模型侧只在还有结果时提供下一页偏移。密钥在分页前脱敏，字符偏移对应脱敏后的文本。

文件分页时，`cut_reason` 区分显式行数或条数（`requested_lines`、`requested_limit`）、默认上限（`default_lines`、`default_limit`）、读取的 `tokens` 或 `chars` 预算、搜索输出预算 `output_budget` 及扫描上限 `scan`。显式传了 `limit` 但提前耗尽预算仍按预算计。行内分片另看 `next_column`。`context_truncated` 只表示模型当前看到的是上下文预览，不会替换工具归档。

### search_text 字面匹配和正则后端

默认按非空、单行字面文本搜索。`queries` 中每项最多 4,096 字符。`include_glob` / `exclude_glob` 使用与 `find_files` 相同的 glob 规则，始终匹配工作区相对路径，排除优先。`context_lines` 为 0–5。模型侧按路径分组，命中显示为 `行号: 文本`，上下文显示为 `行号- 文本`，同页重叠只发送一次，命中优先。`[truncated]` 表示该行被缩短。`files_only=true` 返回去重的 `files`，此时偏移计数匹配文件；默认模式计数匹配行。搜索支持取消，翻页仍会重新扫描。

设置 `regex=true` 时只接受一个 1–1,024 字符的单行 `query`，不接受 `queries`。按行匹配（Python 后端使用 `re.search`，rg 后端优先使用自身正则引擎，部分语法与 Unicode 规则有差异），支持锚点、词边界、分组和 `|` 备选。每行最多计一次，不能跨行匹配。Python 后端忽略大小写时使用 `re.IGNORECASE`，与字面搜索的 `casefold()` 在部分 Unicode 字符上有差异。例如查找普通和异步测试函数，JSON 里的反斜杠需要转义。

```json
{"query":"^\\s*(?:async\\s+)?def\\s+test_\\w+","regex":true,"include_glob":"tests/**/*.py","limit":20}
```

使用 Python 后端时，每次正则搜索启动一个本机 Python 子进程，编译一次表达式。主进程负责路径检查、读取、分页和脱敏，子进程通过管道接收模式和文本，返回跳过的命中数、行号和首次命中位置。只读模式可用，无需 Shell 或外部搜索程序。单文件匹配限时 1 秒，整次搜索预算为 10 秒，等待时每 50 毫秒检查取消。超时会回收子进程并返回错误，丢弃本次部分结果，不自动改用字面匹配。Python 后端的普通字面搜索不启动子进程。

搜索已知文件或目录时，直接设置 `path` 缩小扫描范围。先用具体关键词、较小的 `limit` 和默认的 `context_lines=0` 定位，再用 `read_file` 查看需要的行。路径未知时可用 `files_only=true` 先定位文件。

### 文件编码、忽略规则与扫描上限

文本文件必须是 UTF-8（可有 BOM），单文件上限为 2 MiB；含 NUL 的二进制内容和无效 UTF-8 会被拒绝。搜索长行时，脱敏后尽量展示首次命中附近约 160 token（含命中前最多约 48），上下文行从行首取约 100 token。非零 `column` 是**片段起点**，不是匹配位置或 UTF-8 字节偏移。例如 `42: [column 900] …` 可用 `read_file(path, offset=42, column=900)` 续读。Python 后端将跳过的不可读、过大或非文本文件计入 `skipped_files`。

`find_files` 与 `search_text` 采用自动检测本机 `rg`（ripgrep，依次查找 `PATH` 及 `~/.codex/packages/**/codex-path/rg(.exe)`）的 `auto` 策略：检测到可用 `rg` 时优先借用其目录遍历与目录内文本/正则检索（直接搜索单文件使用 Python），未安装或遇到不支持特性时自动回退到纯 Python 实现；界面标题及详情会标明本次使用的是 `rg` 还是 `py`（该引擎标识仅用于界面展示，不发给模型）。

rg 运行根目录含 `.git` 时以该仓库为边界，避免外层仓库的忽略规则遮蔽独立检出。发现文件时默认遵循 `.gitignore`（含多级目录 `.gitignore` 与 `.git/info/exclude`）并跳过 `.git`、`node_modules`、`__pycache__`、`.venv`、`venv`、`build`、`dist`、`target` 及常见缓存目录、常见二进制与 3D/游戏资产扩展名（如 `.obj`/`.fbx`/`.glb`/`.gltf`/`.dds`/`.ktx`/`.ktx2`/`.tga`/`.pak`/`.spv`/`.wav`/`.ogg`/`.mp3`/`.ttf`/`.otf` 等）、符号链接和 Windows 目录联接（junction）。`find_files` 和 `search_text` 遇到受保护的子路径时会跳过该项，无法枚举的子目录计入 `skipped_directories`，扫描继续进行。显式指定受保护的 `path` 会返回 `PATH_DENIED`，指定无法枚举的目录会返回 I/O 错误。

工作区内的发行源码及资源、非密钥配置 `config.json`、`.miniagent/` 和自定义存储目录中的日志与会话均按普通文件处理。可用 `list_directory`、`find_files`、`search_text` 和 `read_file`，写入沿用当前审批模式。递归搜索可能将其他项目的历史对话带入模型上下文，建议指定所需目录。MiniAgent 用户配置目录下的 `keys/`、`*.key` 凭证文件和 ChatGPT 认证文件仍受保护。

每次发现最多检查 30,000 个目录项、10,000 个文件。超出上限时会保留已检查范围内的结果，并返回 `scan_truncated: true`，此时应缩小 `path` 范围。目录遍历复用枚举时取得的文件类型等信息。`search_text` 遇到 `Project/**/*.py` 这类带固定目录前缀的 `include_glob` 时会跳过无关子目录。默认没有路径过滤时，只为要返回的匹配计算相对路径。

搜索先检查文件大小。字面搜索在全文没有关键词时跳过逐行处理。区分大小写的单词搜索在无需上下文、文件使用 LF 或 CRLF 换行时直接定位命中行。分页期间若目录内容变化，结果顺序也可能变化。

## 文件修改

| 工具及参数 | 要求 |
| --- | --- |
| `write_file(path, content)` | 创建新文件或完整覆盖已有 UTF-8 文件（含零字节空文件），自动创建缺失父目录。支持工作区外的绝对路径、`~/`、`..` 和有效目录链接，审批及结果显示实际外部路径；拒绝覆盖符号链接。 |
| `edit_file(path, edits, reuse?)` | 对已有 UTF-8 文件（含工作区外绝对路径、`~/` 与 `..`，审批标明 `Edit outside workspace`，拒绝通过符号链接写入）执行 1–64 处局部替换。`edits` 为非空数组 `[{"old_text": "...", "new_text": "..."}, ...]`，所有项基于原始文件预检并原子提交。 |

Windows 覆盖已有文件时，如果替换操作返回 WinError 5、32 或 33，分别等待 30、80、150 毫秒，最多再试三次。每次重试前检查取消、目标路径、原内容和暂存内容，不改权限、不解锁文件。持续失败时停止并报告，不重跑整个工具调用。

新建文件优先通过临时文件和硬链接完整发布；Python 缺少硬链接接口或文件系统不支持时，回退为独占创建。覆盖已有文件或 `edit_file` 修改先在同目录暂存临时文件并保留原文件权限，再通过 `os.replace` 原子替换。

例如，读取 `src/main.py` 后，可用 `edit_file` 一次完成同一文件的多处替换：

```json
{
  "path": "src/main.py",
  "edits": [
    {"old_text": "timeout = 10", "new_text": "timeout = 30"},
    {"old_text": "retries = 1", "new_text": "retries = 3"}
  ]
}
```

### edit_file 匹配、预检与重用

`edit_file` 对每项 `edits[i]` 在**原始文件内容**上按顺序采用三级安全匹配：精确字面匹配 → LF/CRLF 统一匹配 → 整行尾空白（空格/制表符）归一化匹配。每项必须唯一匹配，且所有命中区间互不重叠、互不嵌套。任意一项未找到、歧义或重叠时整次调用中止（`files_modified: false`，文件零修改），返回 `EDIT_CONFLICT` 以及失败的 `edit_index`、候选行号、附近带行号原文窗口（`context`，先脱敏后限长）与预期文本对比。空文件无文本可替换，需改用 `write_file`。

单项可加 `line`（从 1 开始），仅接受从这行开始的唯一文本匹配，不能只按行号写入。`reason` 区分 `not_found`、`ambiguous`、`overlap`、`empty` 和 `file_changed`。若失败锚点的局部原文完整，可直接纠正；否则按 `recovery` 补读。重叠项应合并后完整提交。

部分锚点失败时可返回一次性 `reuse`。例如 `failed_indices: [1,3]` 表示下次 `edit_file` 带这个令牌、同一路径和**仅第 2、4 项**的完整纠正内容（按下标顺序）。内存最多保留 8 份预检，快照和编辑文本预算合计 8 MiB，超限先淘汰最旧项。令牌仅限本会话本轮的同一文件，其他文件的编辑不会直接使它失效。`preflight_expired` 表示令牌不可复用，不等于文件被修改；`file_changed` 表示原文件已变化。修正后仍对原文件字节、整批锚点、重叠和大小重新检查，再按完整 diff 审批；令牌失效或文件变化时须重新读取并提交整批。

### 审批、并发写入与历史兼容

修改前会展示 unified diff 并调用权限回调。在确认模式下等待批准，在信任模式下仍展示修改。使用相同工作目录的 MiniAgent 在批准后取得工作目录写锁，在锁内复查目标原始内容是否被并发修改，若发生变化则返回 `EDIT_CONFLICT` 且不写入；新建文件等待审批期间若同名文件已被创建同样返回 `EDIT_CONFLICT`。等待工作目录写锁期间可用 Ctrl+C 取消。

替换时保持原文件编码、权限及已有 LF/CRLF 换行，新增文本沿用对应位置的换行形式。成功时，模型收到修改状态与路径（`write_file` 另带 `created`，`edit_file` 另带 `edits_applied`）。当前终端可通过审批预览或 Ctrl+T 查看完整 diff；会话归档沿用 diff 长度上限，恢复时超长 diff 显示为截断。历史记录不会重放编辑；旧会话中已退役的 `create_file`/`replace_text`/`apply_patch`/`repair_patch` 仍可只读展示，但不再执行。

锁只协调以同一目录启动、支持此机制的 MiniAgent 内置文件工具。Shell 命令、编辑器、旧版 MiniAgent 和从不同根目录启动的实例仍可独立写入。读取和测试也可能观察到其他会话正在修改的内容。

多文件修改不构成文件系统事务：若操作系统在已替换部分文件后报错，结果明确包含 `partial_write`、`applied_files`，不会自动回滚用户文件。此时应重新读取相关文件再决定后续动作。

工作区没有同名实际文件时，可用 `read_file` 或 `search_text` 显式指定虚拟路径 `.miniagent/logs/compact.log`，由宿主映射到当前工作目录分区的诊断文件，见[压缩诊断日志](usage.md#恢复排错与日志)。该虚拟路径仅可读，不参与默认搜索，指向其他文件的链接不可用。

文件读取、查找、搜索、看图、编辑、写入与 `run_command(cwd)` 均支持绝对路径、`~/` 与 `..`；工作区外写入和编辑沿用当前权限模式并在审批摘要中显式标注外部路径，审批后重新解析路径，拒绝通过符号链接写入、父目录链接失效、循环或目标改变。不同工作区的编辑锁相互独立。所有文件工具与命令 `cwd` 都硬性禁止访问 NTFS 备用数据流、`.git`、`.deepseek_api_key`、`.openai_api_key`、`.api_key`、`.env`、实际的 `.env.*` 文件、`*.key`、ChatGPT 认证文件以及 MiniAgent `keys/`、`~/.ssh`、`~/.aws`、`~/.gnupg` 凭据目录。`.env.example` 可作为普通示例文件使用。需求澄清只读阶段仍严格限定在工作区内。

## Shell 执行

Linux 交互终端中，用户先输入 `/sudo` 后，`run_command` 可显式指定 `sudo=true`。默认 `false`。授权时限 30 分钟，`/sudo once` 只允许启动一次；`ask` 仍逐次确认，`trust` 自动允许，`read-only` 禁止。使用系统 `sudo -n` 运行 `/usr/bin/timeout` 和 `/bin/sh -c`，需要系统策略允许；这意味着允许任意 root Shell，不是限定单个程序的授权。工具不接收密码，也不在认证失败后自动重放。普通命令和文件工具的身份不变。Shell 不是沙箱，直接调用系统 sudo 等程序仍受操作系统自身策略控制。

| 工具及参数 | 行为 |
| --- | --- |
| `run_command(command, cwd=".", timeout?, background?, max_output_bytes?, purpose="task", output_mode?, then?, continue_on_error?)` | 普通任务默认等到退出。有独立并行工作时可设 `background=true` 立即返回 `job_id`。`service` 和 `launch` 默认立即返回。`timeout` 限制进程总运行时间，普通任务默认 600 秒，`service` 和 `launch` 默认 86,400 秒。显式值须大于 0 且不超过 86,400 秒。 |
| `poll_command(job_id, wait?, offset?, max_output_bytes?, output_mode?, find?, total_timeout?)` | 只传 `job_id` 时默认 `completion` 并返回增量日志。显式传 `offset` 或 `output_mode` 时默认 `immediate`，不推进增量游标。 |
| `cancel_command(job_id)` | 取消进程及其子进程。任务状态返回 `cancelled`，未完成的命令为 `ok: false`。 |

长构建和全量测试宜在启动时设置足够的 `timeout`。对仍在运行且未到期的普通非提权任务，可单独调用 `poll_command(job_id, total_timeout=1800)`，将**从启动算起**的总时限增加到 1800 秒，立即返回增量日志。需要同时允许执行和轮询，不适用于只读模式。总时限只能增加且不超过 86,400 秒；不会重启任务，也不恢复已超时的任务。运行满 30 秒的普通任务在轮询结果中向模型提供已用时间、剩余时间和距上次日志输出的秒数。

恢复回合时，即使未压缩，MA 也会提示当前进程不可查询的未完成任务。`last_seen_running` 仅指上次观察时还在运行，不代表现在仍在运行。应检查实际状态，不能自动重放。工具统计区分日志未增长和空返回；未增长不代表故障，可能正在读取旧分页。

### run_command 的多步验证与执行环境

多项验证用独立调用或结构化步骤，避免 `;` 后的成功掩盖较早的失败。例如：

```json
{"command":"python scripts/dev.py check","then":["git diff --check"],"continue_on_error":true}
```

`then` 增加 1–7 步，支持非提权前台或后台 `task`，不可指定 `yield_time_ms`。各步在同一 `cwd` 启动新 Shell，不继承前一步对变量或目录的修改，逐步执行权限与破坏性 Git 检查。共享 `timeout`，前台输出预算默认合计 16 KiB，按步骤均分（总预算至少 256 字节，步骤标题另计）。默认遇错停止；`continue_on_error=true` 只允许普通非零退出后继续，整组仍失败。前台 `steps` 依序记录退出码、任务 ID 和分页信息，`remaining_steps` 是未尝试的步数。前台等待被暂停时跟踪当前任务 ID，收取终态后仍需另行处理剩余步骤，不会自动重放。

`background=true` 配合 `then` 时，全部步骤逐一通过审批后才启动第一步，只返回一个 `job_id`。后台自动推进，合并日志按步标记，`steps` 记录各步状态和日志字节偏移。暂停等待不暂停执行；取消或超时终止当前进程树并跳过后续步骤。命令字符串不拆成多个进程，仍按 Shell 返回的退出码判断。

模型结果包含 `output`、`ok`、`complete`，终态带上可用的 `exit_code`。任务仍在运行或日志可继续读取时，模型收到 `job_id` 和适用的游标。普通失败带 `error_code`，超时、取消或捕获故障带额外诊断。终端和归档还保留 `elapsed`、`timeout`、`remaining`、`cwd`、`status` 等字段。`elapsed` 为已运行秒数，`timeout` 为当前总运行时限，`remaining` 为距离该期限的剩余秒数（最少为 0，终态统一为 0）。轮询不会重置期限，终态耗时不再增长。非零退出码、超时和取消都会令 `ok` 为 `false`。

仅当实际 Shell 为 PowerShell 或 pwsh 时，`run_command` 在审批和启动前检查主命令与 `then` 的常见直接函数声明。若函数名与 `Remove-Item` 的别名 `rd`、`ri`、`rm`、`rmdir`、`del`、`erase` 冲突，整组返回 `POWERSHELL_ALIAS_COLLISION`，请同时改名函数和调用点。别名优先于同名函数，可能把读取变成删除。此检查不禁止正常删除，不执行额外进程，不解析动态代码或外部脚本，也不是安全沙箱。

PowerShell 的 `Select-Object -First N`（含 `select` 简写）可能提前关闭原生管道。当 Git 的 `grep`、`status`、`log`、`diff`、`show`、`ls-files` 直接管道至 `select -First N` 时，MA 对可明确识别的查询语句（含分号分隔的简单语句）在审批前补充 `-Wait`，仍只显示前 N 项，但让 Git 正常输出完毕。审批展示实际命令，结果附带 `shell_hint`。复杂脚本和任意程序不自动处理；优先使用 `search_text`、原生数量限制或 `max_output_bytes`。非零退出仍为失败。

Windows 优先使用 `pwsh`，否则使用 Windows PowerShell（都关闭 profile 并设置 UTF-8）；两者均不可用时才回退 cmd。POSIX 从 PATH 查找 `sh`，找不到时回退 `/bin/sh`，不依赖登录 Shell；这也允许使用 Termux 自己的解释器。运行环境上下文提供实际可执行文件路径、可识别的 PowerShell 版本和常用程序的 PATH 探测结果。内部发现 `rg` 不代表命令行可用；优先用文件工具定位。PowerShell 常见解析错误、缺少程序或上游管道提前关闭时可附 `shell_hint`，不改变失败状态。

### poll_command 的等待模式

通常只需传 `command`。仅当有独立并行工作需要同时推进时才传 `background=true`（立即返回 `job_id`）。旧调用仍兼容 `yield_time_ms`（0–60,000 整数毫秒，超长截到 60,000，不再向模型暴露以避免 Codex 系模型习惯性传 `1000` 引发额外轮询）。负数、布尔值和非法进程时限会报错。轮询用 `wait` 选择行为：

- `completion`：普通任务等到退出或原进程超时，服务和仅启动任务最多等 5 秒。
- `output`：最多等 30 秒，进程退出时提前返回。增量或分页读取时，指定位置已有未读内容就立即返回；配合 `tail` 等快照视图时等待调用之后的新输出。交互式短等待仍受本轮剩余预算限制。
- `immediate`：立即读取，不等待。

旧调用仍接受 `wait_for_completion`（真对应 `completion`，假对应 `output`，显式 `wait` 优先）及 `wait_ms`（非负整数毫秒，超过 300,000 自动按 300,000 处理，0 不等）。显式日志视图带旧 `wait_ms` 时仍默认按 `output` 等待。这些旧参数不再展示给模型。窗口用完时，进程继续运行。增强终端按 Esc 暂停等待，已启动的命令保留原 ID 和截止时间。增强终端运行中，空输入时按 Ctrl+C 并选择“取消任务”可停止本轮命令。选择“后台运行”保留原任务直至本轮结束，选择“退出”会清理全部受管进程。普通终端按 Ctrl+C 直接中断。

`/jobs` 按启动时间从新到旧列出当前进程管理器保留的命令，命令摘要脱敏后最多显示 120 个字符。查看列表不会推进输出游标，也不会代替模型收取终态。执行窗口可在任务中通过 `/jobs` 选择并确认停止，或使用 `/cancel ID` 直接停止指定进程树。模型后续收到的取消结果会注明由用户取消。

### 输出模式与字节预算

`max_output_bytes` 限制本次 `output` 和 `output_tail` 合计的 UTF-8 字节数，可显式设为 256–65,536。省略时运行中为 **2 KiB**，成功终态为 **16 KiB**，失败终态为 **24 KiB**。`run_command` 默认提供运行中尾部或结束时的首尾快照。默认 `poll_command` 从该次启动结果或上次默认轮询的末尾继续读取。没有新输出时 `output` 为空，状态和退出码仍会返回。可以随时指定 `output_mode=tail`、`output_mode=head_tail` 或按 `offset` 单独查看已保留的日志，各自不推进默认轮询的游标。

默认普通命令和普通任务的终态等待不消耗交互回合的 30 秒短等待预算。限时等待累计用完预算后，运行时在请求模型前接管未完成的必需任务，自动轮询会写入会话，本身不请求模型。

编译或测试若返回 `complete: false`，用 `poll_command(job_id)` 等待终态，再检查 `ok` 和 `exit_code`。常规 `unittest` 验证使用 `-q`，需要逐项测试名称时使用 `-v`。

- `page` 按 `next_offset` 逐页读取保留的日志。只要显式传 `offset`，包括 `0`，且未指定其他视图，就选用页模式。收到终态后，按需读取剩余输出。
- `head` 只返回开头。`head_tail` 超出单次预算时分别在 `output`、`output_tail` 给出首尾，`next_offset` 仍紧跟开头页。
- `tail` 在 `output` 返回最新片段。若报告 `truncated`，可传 `offset=0` 从开头分页。
- 快照模式的轮询在有新输出或任务结束时提前返回。立即读取当前快照可用 `wait="immediate"`，等待终态可用 `wait="completion"`。

### 保留范围、分页和日志查找

每个任务最多保留 1 MiB 脱敏输出。超出后保留约一半开头和一半滚动尾部，按完整 UTF-8 字符切分；不写额外日志文件。`total_bytes` 是累计产生的脱敏输出量，`captured_bytes` 是当前保留量，`dropped_bytes` 是已丢弃量。`head_end_offset` 和 `tail_start_offset` 描述保留边界，`omitted_range` 明确标记未保留的半开字节区间；它们不是连续拼接后的虚拟偏移。

读取开头分页时，若发生捕获截断，会另附最新 `output_tail`，尾部预览不会推进 `next_offset`。运行中返回的 `output_tail_end_offset` 可用于等待预览后的新输出。终端和归档还提供 `output_tail_offset` 和 `tail_start_offset`。请求偏移落在丢弃区间时跳至当前尾部起点，`skipped_range` 标记跳过的字节区间。滚动期间尾部起点可能变化，因此旧游标也可能触发显式跳过。绝对偏移超过 `total_bytes` 或切开保留的 UTF-8 字符会报 `INVALID_OFFSET`，并给出可重试的 `next_offset`（末尾或该字符起点）。

`poll_command(job_id, find="Traceback")` 从 `offset`（默认 0）立即查找 1–256 字符的区分大小写字面量，不能同时指定输出模式或等待。`found` 只说明保留区是否命中，不表示任务成功。命中页从 `match_offset` 开始，查下一处时用 `next_match_offset`；不会跨越已丢弃的中段或推进默认增量游标。

### 任务终态、槽位回收与取消

默认 `purpose=task` 必须返回终态结果才能接受本轮最终答复。`service` 用于持续运行的服务。`launch` 仅用于用户明确要求启动后立即返回的任务，首次等待时间为 0。服务和仅启动的任务可在当前会话的后续回合中继续运行，也受 `timeout` 和会话生命周期约束。

最多保留 32 个任务槽位，必要时首先回收可回收的旧槽位。默认任务需先返回终态才可回收，服务和仅启动的任务结束后即可回收。进程、输出和任务 ID 均只存在于当前运行中。

等待通过条件变量接收输出和任务完成通知。有外部取消事件或允许追加输入时，最多每 250 毫秒检查一次这两个信号。追加输入只结束本次等待，进程继续运行。

仅当前进程中保留的任务可实时轮询或取消。任务被回收或进程更换后，轮询可从当前会话已配对的归档返回已知终态（`job_state=archived`、`pollable=false`），不恢复日志或执行查找。用 `read_history(id=archive_id)` 或 `read_tool_result(tool_call_id=archive_ref)` 查看原记录。只有运行中记录或 ID 未知时仍返回 `uncertain: true`，不自动重放命令。命令在执行前展示命令内容与目录并经过权限回调。路径检查用于减少操作失误，Shell 仍具有当前操作系统用户的权限，不是沙箱。

### read_history 归档回读

`read_history` 按会话归档 ID（从 1 起）读取原始消息 JSON。offset 与 limit 是字符单位，默认每页 8000 字符，最大 24000；只读，不重放工具。

## 参数兼容

当前工具的可选参数接收 `null` 时使用工具默认值。未知参数和必填参数仍按原规则校验，保留显式的 `false`、零、空数组和空字符串。`edit_file` 额外兼容模型偶发提交的顶层单处替换形式 `{"path", "old_text", "new_text"}` 以及字符串化 JSON 的 `edits` 参数，执行前统一归一为标准 `edits` 数组。
