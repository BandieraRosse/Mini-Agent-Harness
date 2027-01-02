# 使用指南

通过[本地知识库与配置](knowledge.md)了解语料导入、向量服务、文档导出、自定义 Agent 和 Skill 资源管理。Web 侧栏提供相同的管理入口，密钥只在终端配置。

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

## 需求澄清

终端输入 `/clarify 任务`，或单独输入 `/clarify` 让下一条新任务先做只读调查。启动参数 `--clarify` 同样只作用一次。`--max-questions N` 指定最多回答几次，默认 3，必须为正整数，单独设置不会启用澄清。

调查可能不提问。答复时输入空行或 `/stop` 可取消任务，达到上限或模型确认已足够明确时进入原权限下的任务执行。只想梳理需求时请同时使用 `--read-only`。澄清依赖终端问答，仅支持文本和工作区文件，待发附件不会被消耗。详见[适用场景、示例与实验依据](clarification.md)。

## 联网搜索与网页读取

默认 `/search auto`。内置 8443、官方 OpenAI 和官方 DeepSeek 的 Responses 请求优先使用厂商搜索：8443 上的 GPT 与 Claude 声明 `web_search`，DeepSeek 声明 `deepseek_web_search`（含深度搜索的打开页面步骤，单步失败不影响整轮）。Gemini 保留本地 `web_search` 工具，由独立的 Google 原生搜索请求执行。其他端点、Chat、逐次审批模式或接口明确拒绝厂商搜索时，提供 MiniAgent 的 Bing 搜索。

厂商搜索直接在服务端进行。搜索前模型写的引导语（如“我先搜一下”）单独显示，随后是搜索卡片和答复；网关不返回消息阶段时也按搜索位置拆分。搜索卡片显示在对应回复正文之前，来源合并自搜索记录（`action.sources`、Claude 网关的 `results`、DeepSeek 的 `page`）和正文引用（`url_citation`、`web_search_result_location`），被引用的来源排在前面，最多显示 20 条。接口没有返回任何来源时显示“未返回来源”。若模型没有发起搜索，不会自动重发整轮。

用 `/search` 查看状态，`/search off` 关闭，`/search on` 恢复自动。`/search bing`、`/search exa` 指定本地引擎，`/search native` 要求厂商搜索，不能配合 Chat 或逐次审批。设置跨项目和重启生效。终端与浏览器可用 `--search`、`--no-search` 临时覆盖开关，`--search-mode auto|native|bing|exa` 指定模式。已保存的关闭偏好继续生效。

```bash
miniagent "阅读 https://docs.python.org/3/library/asyncio.html 并概括用途"
miniagent --search --ask
miniagent web --no-search
```

### 本地搜索与外部请求

网页读取和本地 Bing 搜索无需搜索密钥。Bing 查询词和域名条件发送给 cn.bing.com。先请求 RSS，结果为空、相关性低或域名过滤后无匹配时，可改写一次查询再查 RSS，仍不足时尝试 HTML。网络或格式异常可直接尝试 HTML。一次搜索最多发出 3 次请求，各自审批。拒绝审批、验证码、HTTP 401、403 或 429 会停止搜索。

建议每次只查一个主题。例如先查“大模型发布”发现线索，再按精确型号搜索，最后用 `web_fetch` 查看官方公告。用 `domains` 指定允许的来源。搜索结果的相关性评分只衡量主题匹配，RSS 日期可能反映抓取或更新。问“本周发布”时还要核对原文发布日期。

如需改用 Exa，在终端 `/settings` 选择「设置 Exa 搜索密钥」，可仅本次使用或保存到用户配置目录的 `keys/exa.key`。启动时优先使用环境变量 `EXA_API_KEY`。配置密钥不会自动开启联网。选择 `/search exa` 后搜索只向 Exa 发送查询词和域名过滤条件，可能产生费用。读取网页会直接访问目标地址。查询、URL 和返回内容会进入模型上下文及已启用的会话归档，避免输入机密信息或带令牌的网址。

开启后，`ask` 模式逐次审批查询和网页请求（包括重定向），`trust` 和 `read-only` 模式自动执行。若只想分析本地代码，可用 `--read-only --no-search`。关闭联网工具不限制 Shell 或模型接口的网络访问。详见[工具参考](tools.md#联网工具)。

厂商搜索卡片显示动作状态、可解析来源数和最多三个域名，展开可查看脱敏链接及返回的标题。回答引用单列。已请求但响应没有来源字段不表示检索失败；空列表仅表示观察到该字段为空。旧摘要不能用于推断动作数或成功率。`/usage` 非交互输出的「审计」和「历史」按含动作的响应统计已请求、未请求和不支持来源扩展的次数（无请求记录的不计），按动作统计来源字段状态，来源和回答引用分别按响应内脱敏 URL 去重后累加。仅匹配到流式起止通知的动作参与平均客户端观察耗时；不等于服务端耗时，也不计入本地工具用时。没有独立计费数据时不分摊模型用量。

可用以下环境变量独立控制，改变后重新启动：

- `MINIAGENT_SEARCH_RECORD=0`：新响应只保存兼容摘要，不写结构化详情。`MINIAGENT_SEARCH_STATS=0`：隐藏原生统计。
- `MINIAGENT_SEARCH_SOURCES_BASE`：不设置时，主模型 Responses 声明 `web_search` 即默认请求 `web_search_call.action.sources`。设为 `0` 禁用扩展，或填入 API base（不含凭据）只对完全匹配的接口请求。HTTP 400/422 明确拒绝此选项或单独的 `include` 参数时，移除扩展重试一次，当前客户端后续请求不再追加。缺少来源或列表为空不会触发重试。

回滚前先备份完整会话（含增量日志）。0.6.8、0.6.10 可读兼容摘要，但旧版 Chat 会把新增字段带入请求。不要直接在旧版 Chat 续用含新字段的归档。仅在隔离副本中用新版合并增量并保存检查点，再移除副本各助手消息的 `native_search`，保留 `search_notes`，离线核对消息数、工具配对和请求体后再用。关闭记录开关不会清理历史。

## 启动与模型

只有系统 Python 的远程服务器，可以从自建分发服务下载安装；无需 pip 或 Git，见 [分发与安装](distribution.md)。

```bash
# 安装后运行（建议使用虚拟环境或 pipx）
python -m pip install -e .
python -m miniagent -C /path/to/project

# 安装命令及增强输入（建议放在虚拟环境或用 pipx）
python -m pip install .
miniagent -C /path/to/project

# 一次任务；默认信任当前运行，也可用 --trust 显式指定
miniagent -C /path/to/project --trust -p "修复失败测试并验证"

# 需要每次文件修改和命令执行前确认
miniagent -C /path/to/project --ask

# GPT API（默认使用 CLIProxy）
miniagent --provider openai --model gpt-6.2-sol

# 默认中转的 Luna，使用 Responses 和高思考档
miniagent --provider openai --model gpt-6-luna --reasoning-effort high

# Google AI Pro 经同一 CLIProxy 网关调用 Gemini
miniagent --provider openai --base-url https://124.221.221.10:8443/v1 --model gemini-4-neon-xhigh

# Google AI Pro 经 CLIProxy 调用 Sonnet 5.5 高思考档
miniagent --provider openai --model claude-sonnet-5-5-high

# 网关的 Opus 高思考档
miniagent --provider openai --base-url https://124.221.221.10:8443/v1 --model claude-opus-5-5-high

# OpenAI 官方接口
miniagent --provider openai --base-url https://api.openai.com/v1 --model your-model

# 指定 GPT 服务 URL
miniagent --provider openai --base-url https://example.com:8443/v1 --model your-model

# 无保存、普通终端
miniagent --no-save --plain

# 仅本次启用任务计划工具（默认关闭）
miniagent --update-plan
```

### API 地址、路由与模型选择

`--base-url` 可填服务根路径、API 前缀或完整接口路径。`openai` 来源的根地址自动补 `/v1`。在 `auto` 模式下，官方 DeepSeek、OpenAI 和内置中转 8443 默认使用 Responses。8445 和其他自定义网关默认使用 Chat Completions。完整路径 `/responses` 或 `/chat/completions` 锁定对应协议。两个同前缀接口共用密钥。仅允许 HTTPS，本机 loopback 可用 HTTP。

用 `/api` 查看生效协议，`/api chat` 或 `/api responses` 强制选择，`/api auto` 恢复自动。启动参数 `--api-mode auto|responses|chat` 可覆盖协议偏好。仅在自动模式且接口明确拒绝 Responses 时回退 Chat。收到内容后断流、认证失败、限流或超时都不会触发跨协议重发。

`/model` 默认选中当前模型。列表顶部的「切换 API 来源 / 编辑网关地址」可选择 DeepSeek API 或 OpenAI 兼容 API，后者可修改地址。确认更换来源或地址后立即新建会话并打开新来源的模型列表；此时退出列表会沿用新来源的默认或上次所选模型。原样确认不重置会话。

同一来源下先选模型，再按模型能力决定是否选择思考档位。增强终端在档位选择时按 Esc 返回模型列表，手动指定模型时返回名称输入框。确认前保留原模型。在默认 CLIProxy 网关下，同一模型带 `-low/-medium/-high/-xhigh/-max` 后缀的多个变体会折叠为同一基础模型条目，第二步只列出网关实际返回的档位并直接映射到对应后缀 ID（不再重复发送 `reasoning.effort`）；单变体后缀模型、专用模型、已下线模型及 `claude-haiku-*` / `*-flash-lite` / `*-thinking` 等固定模式模型会跳过第二步。

其余通过请求参数控档的模型（如 GPT、DeepSeek 或自定义网关模型）按来源和模型记忆档位：`auto` 沿用上游默认（对已知模型族会在菜单中标注上游默认档位），DeepSeek 可选 `none/low/high/max`，OpenAI 兼容来源按已知模型族裁剪交互菜单（如 `gpt-6.3-astra`、`gpt-6.2-*`、`gpt-6.1-sol`、`gpt-6-astra` 在 Responses 下提供 `low/medium/high/xhigh/max`、`gpt-6-luna`/`gpt-6-sol` 另含 `none`，Chat 协议隐藏 `max`，未知/自定义模型回退展示完整 `none/low/medium/high/xhigh/max`）。直接使用 `/model claude-opus-5-5 high`、`/model gpt-6.3-astra max` 或 `--reasoning-effort max` 也可指定任意合法档位，不受交互菜单裁剪限制。旧配置中已选的 Responses Luna 首次迁移保留 high。

### 思考显示与消息阶段诊断

`/thinking` 直接选择当前模型的思考强度，`/thinking high` 等价于在 `/model` 中为当前模型选 high。运行中修改将在下一次工作、目标复核或网络重试时生效。不要把思考强度和显示偏好混淆。

在 `/settings` →「思考内容显示」中，`auto` 优先展示返回的思考文本，其次显示公开摘要。`full` 默认展开，`summary` 仅看公开摘要，`off` 隐藏文本。这是显示偏好，推理用量与会话回放独立处理。启动时可用 `--thinking-display`。

排查模型是否提供阶段信号时，可运行 `miniagent --provider openai --model gpt-6.2-sol --phase-diagnostics`。该选项默认关闭；启用后，终端在收到无阶段正文时显示诊断，包括接口类型、结束原因、常见位置是否出现阶段字段，以及正文标记是否被采纳。成功回复的阶段诊断不写入会话文件。它只反映客户端看到的响应，不能单独判断是模型还是网关漏发。

Chat Completions 流解析失败时，会话 `last_failure.stream` 记录事件计数、生成状态、是否读到 [DONE] 等信息。启用 `--phase-diagnostics` 后还保存最近五个 JSON 事件的结构摘要，包括已知字段名、文本长度、工具数量、结束原因及用量标记。摘要不记录正文、工具参数、未知字段名或请求头。

### 模型名单与网关能力

提供 `deepseek` 和 `openai` 两种来源，后者使用 OpenAI 兼容接口及服务 API key。默认模型分别为 `deepseek-flash` 和 `gpt-6.3-astra`。显式指定的模型优先于已保存的选择，两者都未指定时使用默认模型。`login`、`logout`、`login-status` 和 `--account` 已移除。

OpenAI 兼容 API 的内置默认地址是本项目服务器的 CLIProxy `https://124.221.221.10:8443/v1`，8444 端口是用量面板。已有保存的地址仍优先使用，可在 `/model` 顶部修改。旧 `.openai_api_key` 仅迁移到 OpenAI 官方地址。

Windows、Linux 和 Termux 使用同一发布包和同一内置默认地址。升级保留各系统用户目录中的配置，因此旧地址可能覆盖默认值；在 `/model` 顶部选择 OpenAI 兼容 API，地址输入框中输入 `default` 即可恢复上述云服务器地址并保存，留空则保留已有地址。更换地址后需配置对应服务的 API key。

启动模型菜单和无参数 `/model` 在有凭据时优先复用内存/磁盘缓存的模型列表并在后台刷新（`/model refresh` 强制重新查询 `/models`，不含密钥）。打开 `/model` 时若没有可用凭据，直接显示本地候选，不要求先输入密钥。查询成功后只显示服务返回的 ID。当前模型在列表中时显示「当前」，切换模型不改变顺序。查询失败时保留已有候选，首次查询前使用本地候选。手动输入、`--model 名称` 和 `/model 名称` 可直接指定 ID。

默认 CLIProxy 网关按完整 ID 匹配 [固定名单](../miniagent/model_menu.py)。网关返回但当前版本未收录的型号在顶部标记 `NEW`，按 ChatGPT、Gemini、Claude、其他排列。标记只说明尚未收录，不能确认发布日期或可用性。后续版本将型号编入固定名单后，标记消失。

固定名单先按 ChatGPT、Gemini、Claude 依次列出各家的最新代，再以相同顺序列出上一代，最后列出历史、专用和已下线型号。空组自动隐藏。其他接口保留服务返回的顺序，不标记 `NEW`。

### Google AI Pro 模型

从 `/model` 顶部选择 OpenAI 兼容 API 并确认 CLIProxy 地址，通过 `/settings` 保存 CLIProxy 的客户端 API key，再用 `/model` 刷新并选择 Gemini 或 Antigravity 提供的 Claude 5.5（`claude-opus-5-5-{high,medium,low}`、`claude-sonnet-5-5-{high,medium,low}`）。网关会按账号权限、服务配置和模型别名公布目录，MiniAgent 显示所有返回的 ID。离线候选包含 Gemini 4 的 `neon`、`helium`、`hydrogen`、`carbon`，以及 3.8 Flash Tiered、3.5 Flash Lite、旧版 3.1/3 系列和 `claude-opus-5-5-high`、`claude-sonnet-5-5-high`。`gemini-4-argon-high` 和 `gemini-3.8-flash-high` 仅在网关返回或已选中时显示，也可手动输入。

Google 账号授权保存在 CLIProxy 服务器，由 Antigravity 路由处理。如果连接了配置有独立 Anthropic 订阅的其他网关，固定名单仍保留对应直连 Claude 型号的分组排序。具体可用性以网关和账号为准。 [Google Antigravity 模型说明](https://antigravity.google/docs/models) · [Gemini 接入运维记录](gemini-integration-runbook.md)

## 本地浏览器

```bash
miniagent web -C ./project
miniagent web --port 0 --read-only -C ./project
miniagent web --resume latest -C ./project
```

从源码运行可用 `python -m miniagent web`。默认仅监听 `127.0.0.1:8765`，用 `--port 0` 自动选择空闲端口。打开终端打印的完整链接，链接中的随机令牌相当于本次访问凭据，请勿分享。远程可用 `ssh -L 8765:127.0.0.1:8765 用户@主机` 转发同一端口，再打开原链接。不要公开代理该服务。

每个服务固定一个工作目录和一个活动会话，多个标签页共享状态。侧栏新建或恢复会话，点击工具行查看详情和差异，点击上下文用量查看统计。展开压缩记录可查看选择过程和最终保留数量，模型建议、摘要、预算、消息索引可分区展开。输入 `/` 查看常用命令，Enter 发送，Shift+Enter 换行。可选择、拖入媒体或粘贴截图，点击附件预览。浏览器选择的本机附件在提交新任务时上传，随后发送到模型。会话恢复后，点附件按钮才从归档读取原件。播放能力取决于浏览器解码器。

默认每条命令和文件修改都需确认，启动参数 `--read-only` 禁用命令和写入，`--trust` 自动允许操作。Shell 拥有服务进程的系统权限。页面不能更改权限、接口或密钥。浏览器只使用用户配置目录内该接口的现有密钥。首次使用请在终端 `/settings` 保存密钥再启动服务。没有密钥也可查看历史和本地统计。模型、接口、保存开关和上下文窗口等沿用启动参数。每次执行一个任务，执行中可中断，关闭标签页不停止服务，终端 Ctrl+C 关闭服务。

## 集中存储

Linux/macOS 默认使用 `~/.miniagent`，Windows 使用 `%LOCALAPPDATA%\MiniAgent`。可通过绝对路径 `MINIAGENT_HOME` 覆盖状态目录。配置与密钥仍使用下节的路径。所有操作同一工作目录的进程应使用相同的状态目录，以共享写锁。

```text
workspaces/<目录名-路径摘要>/
  workspace.json       工作目录绝对路径
  sessions/            JSON 主检查点、JSONL 增量、<ID>.history/ 历史分段、<ID>.media/ 附件
  logs/lifecycle.jsonl 会话建立、恢复、控制权变动、后台、退出及保存失败等事件
  logs/compact.log     最近至多 200 条压缩诊断（总计不超过 512 KiB）
  locks/               会话、日志和项目编辑锁
```

输入 `/session` 或 `/resume` 打开当前项目的会话切换器。打开时只列摘要；在菜单中输入关键词会先匹配标题和 ID，再异步补充正文命中。`/session 超时` 可直接搜索标题及对话中提到“超时”的会话。已归档和空会话默认隐藏，归档记录可在 `/manager` 查看。用 `/resume latest` 或 `/resume ID` 直接恢复。

在 `/manager` 选中会话，或在 `/session` 中按右方向键，查看该会话的合计大小、记录大小（主检查点、增量和历史分段）及附件数量和大小。统计按文件字节数计算，不解码媒体。归档和上下文压缩不会删除历史或附件。确认永久删除会话才会一起删除其分段、增量和附件。

增强交互终端默认用首条任务的文本生成临时标题，并在后台向当前模型额外发起一次命名请求，可能产生费用。只取按现有规则脱敏后的任务文本前 2000 个字符，不发送附件、工作区指令或历史记录。标题请求独立于主任务，用量不计入主对话统计。命名失败或完成前退出、切换会话时保留临时标题。可用 `/rename 标题` 手动命名。使用 `miniagent --no-auto-title` 仅保留本地标题。`--plain`、单次任务、`--no-save`、浏览器和恢复已有对话不会触发模型命名。

运行 `miniagent --list-workspaces` 或 `/workspaces` 查看目录及会话数。使用 `-C 路径 --list-sessions` 按项目查看，`/logs` 输出当前目录最近 10 条压缩诊断。路径以解析符号链接后的实际目录为准，同名目录和不同子目录分别管理。移动项目后会使用新记录。会话管理器不会自动读取、迁移或删除旧项目内的 `.miniagent/`。状态目录含对话和媒体原件，请妥善保护。命令输出仍在内存中管理，作为工具结果进入会话的内容随会话保存。

`/logs` 中 `status` 为 `success` 表示压缩成功，`degraded` 表示摘要可用但原文选择仍有无效项或超预算，`fallback` 表示改用本地策略，`aborted` 表示压缩中止。首次选择的格式、整数 ID、区间数量、前 8 个区间中的合法整数对和校验结果在 `keep_items` 中。重复项单计为 `keep_duplicates`。如有纠正，查看 `keep_retry` 的选择、用量或错误类型。最终保留条数见 `keep_retained`。日志不含消息正文或原始模型参数。

## 用户配置与密钥

交互启动时，若上次保存的 API 来源和地址有匹配密钥，直接沿用协议、模型及思考档位，不请求模型列表。否则依次选择来源、确认 OpenAI 兼容 API 地址、配置 API key 和选择模型。启动时指定 `--resume`、`--provider`、`--model` 或 `--base-url` 会跳过启动菜单。来源和模型菜单默认选中当前配置，首次启动沿用内置默认值。即使远端列表缺少已保存的模型，也可直接选中。非交互输入不弹菜单。`/settings` 管理当前来源的 API key、协议、思考内容显示、Exa 搜索密钥、终端偏好和文件位置。增强终端用方向键和 Enter 选择，在 `/settings` 和 `/model` 中按 Esc 返回上一级，在顶层按 Esc 取消；普通交互终端输入编号，有默认项时留空确认、输入 0 取消，其他菜单留空取消。

用户目录为 Windows `%LOCALAPPDATA%\MiniAgent`，Linux/macOS `${XDG_CONFIG_HOME:-~/.config}/miniagent`。`config.json` 保存联网开关、搜索模式、思考显示、各模型档位、协议偏好、当前来源、各来源模型与地址；`keys/<来源>-<地址摘要>.key` 独立保存 API key。配置不跟随安装版本或项目目录，正常升级不会覆盖。项目指令 `AGENTS.md` 仍从项目读取，会话使用集中存储。

优先级为本次命令行参数、已保存配置、内置默认值。命令行覆盖本身不写回；交互切换会保存。`--trust` 等权限仅本次运行有效。切换来源会保存旧会话、停止后台任务并开始新会话；同一来源切换模型保留上下文。

API key 隐藏输入后默认选中「临时保存，仅本次运行使用」。直接按 Enter 不写入磁盘，只有明确选择「保存到用户目录」才持久保存。增强终端中提示文字可见，仅输入的密钥显示为星号；输入或粘贴后按 Enter 提交。保存文件为一行 UTF-8 明文，POSIX 新建目录 0700、文件 0600；Windows 使用用户目录继承的访问权限。文件工具禁止访问密钥目录和凭证文件。工作区内的非密钥配置、发行源码、日志和会话可按普通文件访问，写入沿用审批模式。Shell 仍使用当前用户权限。`--no-save` 仅关闭项目会话保存，不关闭配置和显式保存的 key。仅本次使用不会删除此前保存的 key；重启后临时 key 消失。

密钥按来源和接口地址隔离，更换地址不会复用旧 key。官方地址的旧 `.deepseek_api_key`、`.openai_api_key` 首次读取时复制到用户目录，不覆盖已有 key。旧 `custom` 配置迁移为 GPT 来源，仅导入接口完全匹配的旧 custom key；旧 ChatGPT 登录来源回退到 DeepSeek，旧 OAuth 文件不读取、不自动删除。无 TTY 时需事先准备对应的一行密钥文件；一次任务的隐藏输入不会自动保存。不读取环境变量，不提供 `--api-key` 参数。

## Agent Skills

内置两个系统 Skill。可在交互中直接输入以下任务，也可以用自然语言描述需求，让模型根据目录选择。

```text
$skill-creator 创建 review-notes，检查会议纪要中的负责人和截止日期
$skill-installer 从 ./shared/review-notes 安装到当前项目
```

两行示例是创建和安装同名 Skill 的两种独立用法。模型调用管理脚本时沿用命令审批，`--read-only` 下无法执行。自行在终端运行以下命令无需模型和密钥。

```bash
miniagent skill create review-notes --description "检查会议决定的负责人和日期" --body "逐条引用决定，列出缺失的负责人或日期。"
miniagent skill validate .agents/skills/review-notes
miniagent skill install ./shared/another-skill
miniagent skill install ./shared/another-skill --update
miniagent skill install https://github.com/openai/skills/tree/main/skills/.curated/pdf
```

- 创建和安装默认写入当前工作区。命令末尾可加 `-C 项目目录` 或 `--global` 指定个人目录。validate 接收 Skill 目录，检查名称、描述、YAML、调用策略和非空 UTF-8 正文。校验通过不代表脚本可信或依赖已安装。
- 只安装可信来源。GitHub 支持公开的 `https://github.com/OWNER/REPO/tree/REF/PATH`，REF 使用不含斜杠的分支、标签或提交号，固定版本建议用提交号。仓库压缩包上限 32 MiB，单个 Skill 最多 512 个文件、合计 16 MiB。安装器只复制所选目录，拒绝链接和隐藏资源，忽略本地 Git 元数据、Python 缓存及旧来源记录，不执行附带脚本。
- 同名安装默认失败。显式 `--update` 要求现有 `.miniagent-source` 匹配原本地目录的绝对路径摘要或原 GitHub 仓库及子目录，可更换 REF。来源匹配不验证作者身份。更新替换整个目录，旧版保存在同级 `.backup-*/名称`，命令会打印位置。手工创建的 Skill 直接编辑并重新校验。
- `skill-creator`、`skill-installer` 两个短名称优先使用内置版本，可用 `$system:skill-creator` 指定。工作区和个人已有同名项仍可用完整来源名称访问。

### 手动编写与调用

把可信的 Skill 目录放在工作区的 `.agents/skills/` 或个人的 `~/.agents/skills/`。启动和交互任务完成后扫描两处的直接子目录。外部修改后可输入 `/skills` 刷新，无需重启。个人目录可能与其他 Agent 共享。示例文件 `.agents/skills/review-notes/SKILL.md` 如下。

```markdown
---
name: review-notes
description: 检查会议纪要中每项决定的负责人和截止日期。
---

逐项列出缺少负责人或日期的决定，并引用对应段落。
```

名称须与目录名一致，使用小写英文字母、数字和分段连字符。运行 `miniagent --list-skills` 无需密钥。交互中输入 `/skills` 查看来源。任务开头可以连续指定多个名称，除内置名称外，默认工作区同名项优先。也可用 `$global:review-notes` 或 `$workspace:review-notes` 指定来源。

```bash
miniagent -C . --read-only -p '$review-notes 检查 notes.md'
```

默认将可自动使用的名称和描述发给模型，由模型判断任务是否需要 Skill。用 `--no-auto-skills` 限制为只提供显式点名的条目。单个 Skill 可在 `agents/openai.yaml` 设置 `policy.allow_implicit_invocation` 为 `false`。此设置控制 Skill 目录和读取工具，不限制普通工作区文件工具。模型读取的正文和参考资料会进入工具历史。请勿在其中放入密钥。

### SKILL.md 与参考资料

简单流程只需 `SKILL.md`。在 YAML 头的 `description` 里写适用场景，在正文里写通用步骤、必做检查和输出要求。某类任务才用到的规则可以放进同目录下的 `references/`，并在正文写明读取条件。例如给上面的 Skill 增加 `references/dates.md` 后，可在正文中添加以下一行。

```markdown
遇到“下周五”等相对时间时，先读 [日期换算规则](references/dates.md)，再检查截止日期。
```

模型先通过 `read_skill` 读完整个 `SKILL.md` 正文。首页附有限的资源路径列表，链接不会自动展开。需要时，模型沿用返回的带作用域 `name`，以 `path="references/dates.md"` 读取规则。正文或所需参考文件若返回 `truncated: true`，保持名称和路径不变，把 `next_offset` 作为下一页的 `offset`，直到读完。不要把 `global:` 等安装位置写死在 Skill 里，否则项目和个人目录有同名 Skill 时可能读错或无法读取。模板、素材和脚本可分别放在 `templates/`、`assets/`、`scripts/`。读取脚本不会执行它。

`miniagent skill validate`、`create` 和 `install` 会检查正文中指向上述四个目录的行内 Markdown 链接和图片。缺失、受保护或指向链接文件的路径会给出警告，退出码仍可为 0，方便分步创建。检查跳过代码示例，忽略外部网址和页内锚点，不验证参考文件正文、脚本依赖或任意文本中的路径。可用 `miniagent skill validate .agents/skills/review-notes` 复查。

校验通过不代表模型能正确选择或执行流程。创建或大幅调整 Skill 时，用一个真实请求检查交付结果，再试一个不该触发的相邻请求和一个缺少前置条件的请求。例如，演示文稿 Skill 应能生成指定大纲，不应接管独立图表任务；没有渲染工具时，应说明只做了结构检查，不能声称已验证视觉效果。

修改文件后在空闲时输入 `/skills` 刷新。下次发起或继续任务时，模型会收到可见目录的增删和描述变化。切换 Agent 的 Skill 范围会立即重建目录。调用策略文件由 YAML 解析器校验，`policy` 若存在必须是映射，`allow_implicit_invocation` 请使用布尔值 `true` 或 `false`。

## JSON Lines 事件

给单次任务或目标加上 `--json`，可从标准输出按行读取 JSON 对象。标准错误保留人类可读的进度、错误和审批提示。接入脚本时分别处理两个流，避免把终端记录混入数据。例子中的 `--read-only` 允许检查文件并禁用 Shell 和写入。

```bash
miniagent --json --read-only --no-save -p "检查配置加载顺序并列出覆盖关系"
miniagent --json --ask --goal -p "修复解析失败的用例，运行 python -m unittest discover -s tests -q 并报告结果"
```

| `type` | 如何读取 |
| --- | --- |
| `run.started` | `session_id` 为会话 ID，内存模式为 `null`。`goal` 表示是否在执行目标 |
| `model.response` | 主循环回复的消息序号 `index`、`usage` 和 `deferred`。缺失的 token 数保留为 `null`，自动压缩等独立请求不在此事件中 |
| `tool.requested` | 调用已记录。`name` 和 `call_id` 可用于跟踪后续结果，尚不能据此断定操作已执行 |
| `tool.result` | 按 `call_id` 关联，含 `ok`、`error_code`、`duration_ms`。后台命令还要检查 `complete` 和 `exit_code` |
| `run.finished` | `exit_code`、`status` 及已采纳的最终答复 `text`。未采纳正文时为 `null`。启动失败可能只有此行 |

目标模式下，产生新消息后，`model.response` 和 `run.finished` 还会包含 `goal_progress`。其中 `used_tokens` 是跨恢复、含自动压缩和目标复核的已知累计用量，`usage_missing` 为真时只能视为下界。复核不单独产生 `model.response`，简短理由显示在标准错误。旧版的 `token_limit`、`deadline_unix` 和 `check_passed` 字段已移除。

只报告本次新消息，`index` 在整个会话中从 1 开始，允许跳号。工具参数、工具返回正文和中间草稿不进入 JSON 流。最终答复和标准错误可能包含项目内容。只将退出码 0 且状态 `complete` 视为完成。未收到结束事件时先检查会话和工作区，避免重复执行命令。模式沿用原有审批设置，默认信任当前运行。自动化任务请按需要选择 `--read-only` 或 `--ask`。

## 目标模式

`/goal` 在普通会话的收尾环节增加一次模型复核，适合需要反复实现、检查、修正的工作。[临时故障自动重试](#生命周期日志与请求重试)不需要启用目标模式。直接写明目标、限制和验收方法，也可以引用项目里的验收清单。例如：

```text
/goal 修复导出重试时重复写入的问题，不改公开接口。补回归测试，运行 python scripts/dev.py check 并报告结果。
```

也可以执行一次后退出。第一条命令建立目标，第二条只在需要继续时使用。

```sh
miniagent --goal -p "根据验收清单修复导出流程并验证"
miniagent --resume SESSION_ID --goal
```

每当模型准备提交最终答复，MiniAgent 会让同一模型结合对话、执行结果和截至该草稿的累计执行时间再判断一次，不提供工具。终端显示结论和一句理由：

- **继续**：指出具体缺口，带着这条反馈继续工作，不交付草稿。
- **已完成**：交付答复，单次执行返回 0。
- **受阻**：说明缺少的外部条件，交付当前答复并停止，返回 1。补齐条件后可恢复。

模型可以连续多次判断「继续」，不因次数或草稿重复而暂停。复核由同一模型完成，不调用工具。行为变化要提供最后一次相关修改后的验证证据，覆盖实际使用路径、相关模块和失败情况。复核会增加请求和用量，不能替代实际测试。普通任务不发复核请求。复核遇到临时故障只重试复核；判断格式无效时暂停，不默认成功。

- 增强终端在输入框右上角显示状态、累计时间和目标摘要。时间包括执行中的重试等待，不含暂停和处理其他任务的时间。旧会话没有记录的时长不补算。
- 用 `/status` 查看摘要，`/goal` 或 `/goal status` 查看目标全文、累计用时、用量、复核与继续次数和最近理由。增强终端可在运行中查看，按 Esc 关闭面板。回到任务输入框后按 Esc 或输入 `/goal pause` 暂停，保留后台作业。暂停后可先问别的问题，再用 `/goal resume` 回到原目标。只加载会话不会执行任务。若当前待续回合就是目标，`/continue` 也沿用目标。
- 每个会话只保留一个目标。完成后可直接设新目标。要放弃未完成的目标，先输入 `/goal clear`，历史、文件改动和已启动的作业会保留。以保留字开头的任务可用 `/goal -- resume 功能排查`。目标正文最多 8000 字符。
- 不再提供目标专属的时间、token 和验收命令参数。旧目标恢复时不沿用这些设置。自然语言限制由模型判断，**不是硬性计时或费用上限**。仍沿用当前权限、必需作业检查和通用 `--max-rounds`。暂停或轮数用尽返回 1。使用 `--no-save` 只能在当前进程内恢复。

## 交互命令

增强终端输入 `/` 默认列出 `/clear`、`/resume`、`/status`、`/model`、`/permissions`、`/skills`、`/search`、`/settings`、`/shell`、`/compact`、`/clarify`、`/goal`、`/diff`、`/help`、`/quit`。有待续任务时增加 `/continue`，有进程记录时增加 `/jobs`。只读查看会话时仅推荐允许的操作，并提供 `/takeover`。输入命令前缀可查找高级操作。`/sudo` 只在安装了可执行 `/usr/bin/sudo` 的 Linux 上提供补全。`/provider`、`/agent`、`/sessions`、`/logs` 和普通输入用的 `/paste` 保留直接输入，不再参与补全。语料库命令仅在[显式启用](knowledge.md)后出现。启动参数分为 `miniagent --help`（常用）和 `miniagent --help-all`（全部）。

在本机前台终端单独输入 `/shell`，从工作区启动交互 Shell，输入 `exit` 返回原会话。Linux、macOS 和 Termux 优先使用 `$SHELL`，再找 Bash、sh；Windows 依次尝试 PowerShell 7、Windows PowerShell、cmd。`ask` 模式确认启动一次，`read-only` 禁用。内部命令以当前用户权限直接执行，不逐条审批，不受 `/jobs` 管理。MiniAgent 不采集 Shell 输入输出，也不发送给模型；Shell 自身可能保存历史。`cd` 和环境变量变动不会带回会话，文件修改会保留。

Web 使用对应的可用操作子集，会话切换走侧栏。以下为终端命令参考，并非所有条目都会出现在默认菜单。

### 会话、任务与后台进程命令

| 命令 | 行为 |
| --- | --- |
| `/help` | 帮助和快捷键 |
| `/clear` | 重新读取 `AGENTS.md` 等指令，保存旧会话、停止旧后台任务、清屏并开始新会话，不改项目文件 |
| `/new` | 同 `/clear` 一样重新读取指令并切换到新会话，但保留终端滚动记录。两条命令若读取指令失败，都保留当前会话和草稿 |
| `/session [关键词]`、`/sessions` | 搜索当前项目的会话标题和对话正文，选择会话打开 |
| `/manager [关键词]` | 选择会话、搜索、查看其他工作区、归档、清理与存储统计 |
| `/view [ID]` | 空闲时只读查看，默认 latest；运行时打开只读预览 |
| `/detach`、`/takeover` | 释放写锁留在查看端，或尝试接管 |
| `/rename 标题`、`/archive [ID]` | 重命名当前会话、归档指定或当前会话 |
| `/resume` | 搜索和恢复会话，→ 查看更多操作；列表底部或 `/resume manage` 进入归档、工作区和存储管理。支持 `/resume ID` 和 `/resume latest`。任务执行中只预览，不切换 |
| `/continue` | 继续未完成的任务，或重试失败的模型请求；不接受参数 |
| `/goal [目标]` | [设置或查看目标](#目标模式)，用 `/goal resume` 恢复，`/goal clear` 清除 |
| `/jobs` | 查看进程详情；增强终端有运行中的进程时可选择并确认停止 |
| `/diff` | 本地查看 Git 工作区全部改动，区分已暂存、未暂存和未跟踪文件，不发送给模型 |
| `/cancel JOB_ID` | 停止指定的后台任务及其子进程 |
| `/shell` | 在工作区打开本机交互 Shell；用 `exit` 返回，仅限可写的前台终端，不接受参数 |
| `/sudo [once\|status\|off]` | [Linux 前台授权](terminal.md#linux-管理员授权)，默认 30 分钟。`once` 限一次，`status` 查看，`off` 撤销；增强终端任务中也可授权 |
| `/save` | 保存；`--no-save` 下提示当前不保存 |
| `/compact [本次压缩要求]` | 立即压缩较早上下文，例如 `/compact 保留设计决策和未通过的测试`。要求只指导本次摘要和保留策略，不会自动启动任务。 |

### 模型、接口和权限命令

| 命令 | 行为 |
| --- | --- |
| `/model` | 同一来源切模型保留上下文；切换来源或更换地址会停止旧后台任务、清除会话审批规则并新建会话。列表中选择模型和思考档位。直接切换用 `/model 名称 [档位]`，强制刷新远端列表用 `/model refresh` |
| `/update` | 手动检查并安装 MiniAgent 更新（便携版默认每次交互启动都在后台检查，可用 `--no-update-check` 跳过） |
| `/api` | 查看或切换 auto、responses、chat |
| `/thinking [档位]` | 只调整当前模型的思考强度；不带参数打开可用档位菜单。 |
| `/settings` | API key、协议、思考内容显示、Exa 搜索密钥、终端偏好和配置位置 |
| `/provider` | 兼容入口，支持 `/provider deepseek` 或 `/provider openai`，保存选择并开始新会话 |
| `/permissions` | 选择 ask/trust/read-only；`rules` 查看本会话记住的命令，`reset` 清除 |
| `/search` | 查看或选择 auto、native、bing、exa、off |

### 状态、用量与附件命令

| 命令 | 行为 |
| --- | --- |
| `/status` | 先看模型、权限、保存状态和完整目录，再看目标（如有）、会话 ID、消息数及可用能力。普通模式另列上下文和累计用量。 |
| `/usage` | 不接受参数。← / → 切换概览、工具、逐轮、窗口、性能，↑ / ↓ 滚动。概览分行显示精确用量、流量和当前上下文。非交互输入保留完整诊断。用 `/logs` 查看压缩日志。 |
| `/media` | 添加附件、粘贴或截图，兼容 `/image` |
| 用量 · 窗口 | 按已提交的压缩分段，列出每个窗口累计请求数、输入、缓存、输出、推理与输入输出合计。当前窗口在最前，压缩请求计入旧窗口。旧会话缺失的分窗数据不推算。 |
| 非交互诊断 · 性能 | 失败分类与最近失败的阶段、HTTP 状态、是否已输出、重试和停止原因（旧记录可能缺失）；当前会话普通与压缩请求的缓存率、未缓存输入和占比，首事件与首输出 P50/P95，最慢请求、重试、工具与后台等待、传输和估算误差。 |
| 非交互诊断 · 审计 | 当前会话的成功率、失败分类、编辑协议、同批与并行、重复和截断等本地诊断。旧 `/stats` 仍可输入，不参与补全。 |
| 非交互诊断 · 历史 | 汇总当前工作区磁盘上的会话（含归档）。未保存内容用「审计」查看。 |
| 非交互诊断 · 预算 | 按当前协议和工具集估算逐工具定义及其余固定请求 token，不带会话历史、不发模型请求。 |
| 用量 · 工具 | 按参数和结果的估算 token 总量降序显示调用、失败次数。非交互输出另列逐次调用明细。`poll_command` 分列模型发起和运行时自动轮询次数。 |
| 用量 · 逐轮 | 按任务查看已收到的模型回复次数、输入、缓存命中、输出和推理 token。自动压缩计入对应任务，手动压缩只计入会话和窗口，不计入任务。 |
| `/paste` | 普通输入下进入多行模式，`/end` 提交 |
| `/quit`、`/exit` | 保存并退出 |

### 工具详情、压缩与运行中排队

安装包默认带上 `prompt-toolkit`：输入 `/` 显示中文命令菜单，方向键选择、Tab 补全、Enter 执行；Alt+Enter 或 Ctrl+J 换行。中文、英文及常见组合字符使用一致的光标与删除规则。原 `/approval` 作为 `/permissions` 的兼容别名保留。

增强终端预览 Responses 正文，完整响应确认后只保留一份。思考文本和公开摘要可单击标题展开或收起。只有推理活动时显示状态，未收到可展示文本时不生成替代内容。

工具默认显示动作摘要和末三行输出。点击标题或折叠提示可单独展开与收起。上下文压缩时默认展开进度与索引，完成后收起，点击可查看每项建议、校验和纠正结果、摘要、预算与消息去向。恢复会话后可在原对话位置查看已保存的压缩记录。Ctrl+T 在原界面切换可读的工具调用详情与输出，不显示内部 JSON 字段，保留输入草稿及光标。PgUp/PgDn 在输入或执行期间直接翻阅记录，不移动输入光标；Ctrl+Home 跳到开头，Ctrl+End 跟随最新输出。输入时 Esc 可从详情返回摘要。`--verbose` 初始启用详情，也适用于输出重定向。

增强终端运行任务或压缩上下文时也可在底部输入补充要求，Enter 立即为下一次请求排队，Alt+Enter 或 Ctrl+J 换行。3 秒倒计时只提供撤回缓冲，不会因此错过当前轮次间隙。空输入时再按 Enter 可确认当前整批消息，跳过剩余缓冲，不中断正在执行的工具。确认后不能撤回。Esc 仍用于暂停。自动压缩期间提交的内容随压缩后的首次常规请求发送；手动 `/compact` 期间提交的内容在压缩结束后作为后续输入处理。

`/compact` 后的文字可以多行，计入压缩请求预算。要求过长时提示缩短，保留原上下文，不静默截断。Token 模式的压缩记录显示脱敏后的要求，回退本地策略时标明未应用。压缩要求不会写入压缩诊断日志或自动重复应用到以后各次压缩。

状态栏显示排队数量。输入框为空时按 Shift+← 可将最新一条尚未发送的输入撤回编辑框，已取走的消息无法撤回。追加输入按顺序在下一次模型请求前加入用户消息，不中断当前请求或工具执行，完整工具调用组的结果先返回。模型准备结束时已有追加输入，会继续处理。审批和设置期间暂停追加输入。运行中可查看 `/status`、`/usage`、`/logs`、`/help`、`/skills` 和 `/diff`，也可以发送跨会话消息、管理进程、调整权限、追加附件、预约模型切换或压缩等。详见[运行中命令及生效时间](terminal.md#运行中命令)。中断或轮次上限后尚未发送的排队输入，会在继续交互时作为后续任务处理；未提交草稿保留，退出程序不会保存待发送队列。普通 `--plain` 模式仍在当前任务停止后接受输入。

普通输入可用行末 `\` 续行，或 `/paste`。默认使用 `trust` 模式，文件修改和命令执行无需逐次批准，仍显示修改或命令预览；`--trust` 可显式指定相同模式。需要逐次审批时使用 `--ask` 或 `/permissions ask`。重定向输入不显示交互提示；在 `ask` 模式下，无法交互审批的修改和命令会被拒绝，默认 `trust` 模式仍允许执行。

### 暂停、继续与等待命令

只读分析可以用 `--read-only` 启动，或输入 `/permissions read-only`；该模式不允许文件修改或 Shell 命令，与 `--trust` 互斥。命令审批时按 A 可记住当前完整命令及目录，避免相同命令反复确认；参数或目录变化仍需审批。规则不写入磁盘，新建/恢复会话时清除；`/permissions reset` 可随时清除。只读模式不会自动停止先前已经启动的进程。

模型可以在执行中输出没有工具调用的进度消息，之后继续工作。最终答复会等必需后台任务的终态返回。接口未提供阶段信号时，正常完成的非空正文可直接通过收尾检查，无需额外请求确认。如果模型提前结束并且回合已标记完成，可直接输入补充要求。阶段标记由程序指令管理，用户无需手动输入。只支持非交互式 Shell 子进程，当前不提供 stdin/PTY 或沙箱。

增强终端运行时按 Esc 暂停当前工作，已启动的 Shell 命令仍可继续执行和修改文件。用 `/jobs` 看状态，用 `/cancel JOB_ID` 停止指定命令。增强终端运行中按 Ctrl+C 先清空未提交的草稿。输入框为空时按 Ctrl+C，用方向键和 Enter 选择取消当前任务、后台运行或停止并退出。后台运行会立即返回 Shell，原任务继续执行，可用 `miniagent --resume ID` 接回运行中的任务或查看结果。关闭保存、等待审批或有输入排队时隐藏后台选项。详见[任务菜单](terminal.md#任务菜单)。普通终端运行中按 Ctrl+C 仍会直接中断并终止所有受管进程。已建立连接的模型流可主动关闭；DNS、建立连接或 TLS 握手阶段仍可能等待 `--timeout`。Ctrl+D 退出（Windows 普通控制台可用 Ctrl+Z 后 Enter）。新建或切换会话、进程退出时会清理该进程管理的命令。

误触 Esc 后输入 `/continue` 或在终端单独输入「继续」，程序沿用原回合，不追加用户消息或通用提示词。仍在运行的必需命令会继续等待，已有结果直接复用。输出截断时保留分段提示。直接输入其他文字会在同一会话开始新回合，旧回合仅在还有必需命令结果待收集时保留，可稍后用 `/continue` 恢复。若任务在另一个已保存的会话里，先用 `/resume` 恢复该会话。退出 MiniAgent 前未保存的后台任务终态，在重启后会报告为未知。

交互回合累计等待命令 30 秒后，MiniAgent 提示仍在等待。必需任务退出后，MiniAgent 自动保存结果并接回模型。增强模式下，等待期间可补充指令，原进程继续运行；单独输入「继续」会接着等。若只需要启动，可以说“先启动，我稍后看结果”。单次运行和非交互输入也会等待必需任务退出，等待以命令超时为限。

增强模式使用持续运行的统一全屏界面，记录、输入框、菜单及审批由程序一起绘制；一轮执行结束后直接在原输入框继续，退出时恢复普通终端，不再回显会话记录。光标只在编辑输入框时显示，包括执行中的补充输入；菜单和审批期间隐藏。审批始终显示完整命令或 diff。`NO_COLOR=1` 关闭颜色，`--plain` 关闭增强交互。完整按键说明见 [终端交互](terminal.md)。

## 恢复、排错与日志

用 `/usage` 非交互输出的「性能」区分模型耗时、工具执行和后台等待。一次模型调用包括内部重试和兼容回退。首事件从调用开始计至首个有效流式事件，首输出计至首段正文、推理或工具输出；非流式请求不推算首输出。分位数只取有记录的样本。准备、序列化、建连、生成和重试等时间有重叠，不可相加。工作用时不含任务外手动压缩。旧会话只统计已记录部分；缺少缓存用量时不把未知当作零。

压缩默认保留工作请求的工具声明和活跃媒体（不含音频），要求模型只返回 JSON 摘要及保留选择，不执行工具。这样能减少前缀差异，实际缓存命中取决于服务端。压缩记录显示每次返回的用量；可用 `/usage` 非交互输出的「性能」查看压缩在全部未缓存输入中的占比（按 token，不是费用）。

默认 token 模式的手动和自动压缩会在集中存储的当前工作目录分区 `logs/compact.log` 留下诊断。文件工具提供只读虚拟路径 `.miniagent/logs/compact.log`。每行一个 JSON 对象，最新在前，所有会话共用最近 200 条。可直接让 MiniAgent “读取 .miniagent/logs/compact.log 前 5 行，分析最近的压缩回退和估算偏差”。读取结果会作为工具输出发送给模型。使用 `--no-save` 时不写日志，旧字符模式不记录。日志写入失败或锁被占用时跳过该次记录。

- `status` 的 `success`、`fallback`、`aborted` 分别代表压缩成功、使用本地策略和未正常完成。排查时结合会话 ID、模型、耗时、`reason` 或 `error` 查看。
- `summary_chars` 为初次摘要长度，超过 4,000 字符会记录提醒。超过 6,000 字符时只精简摘要一次，另记 `retry_usage`、`retry_chars`。可用 `keep_requested`、`keep_invalid`、`keep_retained` 查看请求、无效和最终留在上下文的 ID 数。
- `protocol` 为 `json`（正文）或 `function`（独立压缩函数）。发生切换时 `json_fallback` 标记原因，`json_usage` 保留已收到的首份用量。`requests` 分列各次调用的计时和用量，包括精简与纠正。
- `estimate_ratio` 是服务端输入量除以原始估算量，`guard_estimate` 是窗口检查采用的估算量。
- `before` 和 `after` 是常规请求的估算量。比较压缩请求本身时，用 `request_estimate` 对照同条记录中服务端返回的 `usage.prompt`。未收到用量时无法计算偏差。`user_tokens` 只估算可见用户正文。
- `compact_round` 为当前会话自启用计数以来的成功压缩次数。`user_tokens_before`、`user_tokens_after` 和 `user_tokens_saved` 只统计用户可见原文，排除运行提示。`user_pressure` 显示审查力度，`user_states` 汇总本轮各状态条数，`user_excerpted` 和 `user_archived` 分别统计保留节选和退出活跃视图的用户消息数。
- 日志不记录用户原文、摘要正文、工具参数、请求头或服务端错误正文。完整会话文件仍受文件工具保护。

### 连接错误和流式中断

模型列表和推理连接错误会区分 TLS 意外断开（SSL EOF）、证书验证、DNS、连接拒绝和超时，不输出底层异常中的代理密码或凭据。SSL EOF 表示 TLS 连接被对端或网络中间环节提前关闭，不能据此判断 key 失效或模型无权限；先检查接口服务及网络连接，再重试。自建服务证书必须受系统信任且匹配访问地址；证书失败时需修正服务证书或配置受信任 CA。MiniAgent 的模型请求和模型列表查询默认直连，不读取环境或系统 HTTP/HTTPS 代理配置，包括 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及其小写形式；无需设置 `NO_PROXY`。此设置不修改进程环境，Shell 子进程仍沿用自身的代理配置。证书校验始终开启。

`API stream ended before [DONE]` 表示响应读取已结束，但未收到显式流结束标记；不完整响应中的工具调用不会执行。诊断附带已解析的 SSE 事件数、是否有尚未提交的事件、`finish_reason`、工具调用数和是否收到生成内容，不包含正文或工具参数。`finish_reason=missing/unknown` 表示未收到已知结束原因；工具调用缺少 `[DONE]` 时仍拒绝响应。纯文本收尾和断流重试按[请求重试规则](#生命周期日志与请求重试)处理。兼容服务若在完整 `data: [DONE]` 行后立即关闭、未发送空行，仍可识别明确的结束标记；若最后是完整错误事件，则报告服务错误，而不是用通用断流错误覆盖它。

兼容网关提供 `native_finish_reason` 时，MiniAgent 同时检查上游的结束原因。即使网关报告 `tool_calls` 或 `stop`，上游的 `max_tokens`、安全拦截或无效函数调用等已知异常状态仍会使响应被拒绝。输出达到 token 上限时会显示对应错误，本次响应中的工具调用不会执行。

```bash
miniagent -C /path/to/project --list-sessions
miniagent -C /path/to/project --resume
miniagent -C /path/to/project --resume SESSION_ID --no-save
```

### 恢复、只读查看与接管

`--resume` 和 `/resume` 默认恢复会话最后保存的来源和模型，使用该来源当前配置的地址和密钥。启动时显式指定的模型优先，指定不同来源则使用新来源的配置。恢复不会更改全局模型偏好。恢复记录显示每次模型请求的实际用量，旧会话仅能展示保存过的统计。

同一会话可以在多个终端和 Web 窗口打开。空闲时无需 `/detach`，可在任一窗口发起下一轮。写入前会检查最新记录；其他窗口正在执行任务或仍有受管进程运行时，不允许同时写入会话文件。增强终端和 Web 会同步已保存的消息。

**多个终端同时输入**：同机同用户、同工作区的终端使用 `--resume ID` 或 `/resume ID`，可以向正在执行任务的前台增强终端追加普通文本。双方权限模式必须一致，执行窗口沿用自己的权限和授权；不会转发按键、审批、附件或斜杠命令。执行窗口确认排队后，文本作为用户输入按序加入对话，不是 `/send` 的跨会话消息。审批、停止、断开或不支持共享输入时会提示未发送；收不到回执时先核对历史再重试。

Windows（支持 VT 的控制台）、Linux 和 macOS 的增强终端可用 `--resume` 和 `/resume` 接回本机本用户转入后台的原进程，沿用原模型和权限，不重放历史。权限不同、旧进程不支持或无法接回后台任务时先只读跟进，结束后自动恢复可写。普通终端在下次提交时重新检查。显式 `--view ID`、`/view` 或 `/detach` 会保持只读。

在查看端输入 `/takeover` 可接管空闲会话，或请求 **停止 Ctrl+C 转入后台的任务并接管**。不会抢占其他前台任务。等待超过 5 秒时可稍后重试。原进程退出前会清理受管命令；接管不会撤销已有改动、迁移进程或重放历史命令。旧版本启动的任务不支持交接请求，需等待其释放写锁。

`miniagent --manager` 打开会话菜单。ID 可用最后一段的唯一前缀。标题默认由首条用户消息整理截取。首次提交任务前，打开设置、切换模型、查看状态或直接退出均不创建对话文件。列表和 latest 按最近对话排序，排除空记录和归档会话。可在菜单取消归档或确认删除记录及附件。当前会话、其他进程占用的会话不能删除。

### 生命周期日志与请求重试

生命周期事件独立写入 `logs/lifecycle.jsonl`，单文件约 5 MiB，保留三份轮转备份。日志不包含消息正文、草稿和心跳。关闭会话保存时也关闭这些事件。SSH 增强终端默认 15 秒查询一次终端状态，本机和 SSH 在终端仍连接时保持运行，默认断连等待 30 分钟后退出，见[终端保活](terminal.md#ssh-保活和空闲退出)。

`--no-save` 恢复只在内存中继续，不占用原会话的写锁。内置工具写项目文件时仍使用工作目录写锁；只需分析时可再加 `--read-only`。

会话保存 assistant/tool 的完整对应关系。`workspaces/<目录名-摘要>/sessions/SESSION_ID.json` 是主检查点，同名 `.jsonl` 是其后的增量。0.6.66 起，长会话将较早的消息保存为同名 `.history/` 下的 `.json.gz` 分段。恢复时自动合并，旧单文件会话可直接读取，在下次正常保存时按需分段。**备份或迁移时请整体复制会话的 `.json`、`.jsonl`、`.history/` 和 `.media/`（如有），不要单独移动主文件。** 旧版不能恢复新分段格式，回滚前请保留可用的新版程序及完整备份。

若遇到容量提示或分段损坏，请保留所有原件，不要手工拼接、删改分段或清空增量日志。可在新会话中继续工作。普通检查点和旧单文件最大 128,000,000 字节；主文件与引用的历史分段按解压后大小合计最多 256,000,000 字节，不含附件和待合并的增量。超过旧版 32,000,000 字节限制但未超过新限制的记录可直接用新版恢复。

恢复后等待新指令；输入“检查当前状态后继续”即可。历史中的后台 job ID 不可在新进程使用，需要检查实际文件或重新运行必要的验证。强制关机后的未知结果不代表命令未执行。

普通交互会话、`/goal` 和单次 `--goal` 默认持续重试临时故障，不占额外工作轮数。服务恢复后自动继续，不需要手动输入 `/continue`。增强终端显示原因、次数和倒计时，可按 Esc 暂停。普通终端可按 Ctrl+C 中断。用 `/usage` 非交互输出的「性能」查看重试次数、等待时间和故障分类。

- **网络中断、连接或读取超时**：从 2 秒开始，每次等待加倍，最长 60 秒。单次连接或读取超时可用 `--timeout` 调整（默认 120 秒）。
- **过载、临时限流和服务异常**：识别 HTTP 429、502、503、504 等状态，也识别 HTTP 200 后 Chat、Responses 流或 JSON 中明确的过载等错误。等待从 2 秒逐步增至 5 分钟，成功后重置。正常模型正文不参与错误分类。认证失败、明确的额度耗尽、证书校验失败等需要先排查，不持续重试。
- **普通单次命令和管道输入**（未指定 `--goal`）：默认最多重试 2 次。用户 `config.json` 顶层 `max_retries` 可设 0～5，0 同时关闭持续重试。
- **服务端冷却**：持续重试遇到有效 `Retry-After`（秒数或 HTTP 日期）时取它与本地等待中的较大值，默认接受最长 24 小时的单次等待。有限重试只在 HTTP 429、503 时采用该值，默认上限 180 秒。显式设置 `max_retry_after`（整数秒，0～3600）可覆盖两种上限。要求等待超过上限则停止重试；0 不接受正值，但不关闭本地退避。
- **模型正文已完整输出后的尾包抖动**：在收到完整纯文本回复（Responses 已收到非 `commentary` 的 `output_item.done`，或 Chat 已收到 `finish_reason: "stop"` 且无工具调用）后，等待结束确认的读超时自动缩至 10 秒；若期间发生超时或断连，自动保留完整回复并正常收尾，不再等待完整 120 秒后整段丢失。
- **中途断流**：持续重试时先撤销未提交的正文、推理和工具预览，再请求模型。已归档的工具结果直接复用，不执行残缺调用或重放命令。有限重试模式收到生成片段后停止自动重试。重发请求可能再次上传附件、触发服务端搜索或产生额外费用。

### 回合限制、上下文和输出预算

默认不限制单个任务的模型请求轮数。启动时可用 `--max-rounds N` 设定上限。上限由执行循环控制，不向模型请求注入剩余轮数提示。目标复核计入用量，但不占工作轮数。达到上限后可用 `/continue` 继续，本次上限重新计数，任务累计轮数与用时顺延递增。

本地估算窗口默认 300,000 token，可用 `--context-tokens` 设置，最少 16,384。该设置不会扩大服务端容量。如果端点只支持 256,000 token，请指定 `--context-tokens 256000`。旧 `--context-chars` 是显式字符预算覆盖，仅用于兼容。

普通请求默认最多输出 32,768 tokens，小窗口默认最多使用窗口的一半。可按服务端支持的上限调整，例如 `miniagent --max-output-tokens 65536`。若网关拒绝该值，请调低上限。模型明确报告输出触顶时，程序丢弃未完成的回复和工具调用，保留已有工具结果。若还有可用轮次，会自动请求模型精简回复、分段处理。每次提交任务或执行 `/continue` 最多自动重试一次，占用一轮，输出额度不变。再次触顶时暂停，可用 `/continue` 继续。

普通请求预留输出额度与 4,096 token 余量。普通文本请求优先使用接口返回的输入和可回放输出用量，仅估算新增部分。模型、工具或历史前缀变化时重新估算。`/model` 不会自动改变窗口。模型可见总输入（含系统指令、工具定义和历史）达到 256,000 token 时自动压缩；即使调大窗口，触发线也不再提高。小窗口或较大输出预留可能使压缩提前。压缩请求单独预留预算，通常用一次模型请求提交摘要和保留策略；也可用 `/compact` 手动触发。详细机制见 [架构](architecture.md#压缩)。

修改失败时，错误会显示并交回模型。待替换原文不匹配时需要重读文件；重复匹配需要提供唯一上下文。长命令日志默认在运行中展示最新输出，结束后展示首尾。模型可按需分页读取保留的日志。工具细节见 [tools.md](tools.md)。

## 官方协议参考

- [DeepSeek 模型与别名](https://api-docs.deepseek.com/quick_start/pricing/)
- [DeepSeek Responses API](https://api-docs.deepseek.com/api/create-response/)
- [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)
- [OpenAI 流式调用](https://developers.openai.com/api/docs/guides/streaming-responses)
- [OpenAI Function calling](https://developers.openai.com/api/docs/guides/function-calling)
- [Codex CLI 交互参考](https://learn.chatgpt.com/docs/codex/cli)

这些链接用于核对协议和交互设计；MiniAgent 是独立实现，不依赖 Codex CLI。

## 图片输入

MiniAgent 的多模态能力尚未完全成熟。内置指令要求仅在检查具体问题时少量使用图片和音频工具，每次只看一张图或听一段音频，立即记录观察结果，避免批量处理、反复检查和不必要的读取。这不改变用户附件上限。

`--media`、`--image` 和 `-i` 共用附件队列，交互命令 `/media` 与 `/image` 相同。图片和录音可以一起发送，每轮最多 4 个用户附件，每个最多 4 MiB。`--image-detail auto` 默认由服务端决定清晰度；也可以选 `high` 或 `original`，后者在 Chat 下映射为 `high`。

### 音频输入

内置 OpenAI 兼容网关的 `gpt-6.3-astra` 使用 Responses 时，默认可以直接提交 PCM WAV 或 MP3，不需要转写。用 `/media` 查看当前音频通道。单次请求音频合计最多约 20 分钟。

**每次提交，音频只随下一次工作请求发送。** 收到有效回复后，后续工具调用和追问只沿用已有的文字记录，不会自动重传音频。压缩和目标复核不带音频。如果需要重听，可用 `/media #编号` 重新附加，或让模型再次调用 `listen_audio`。网络重试或未收到有效回复后续跑，可能再次上传。

```bash
miniagent --provider openai --model gpt-6.3-astra --image-detail original -i ui.png --media demo.wav "结合截图和录音检查提示音"
miniagent --provider openai --model gpt-6.3-astra "用 listen_audio 听取 long.wav 从第 120 秒开始的 10 秒，检查是否有爆音"
```

- 在支持音频的 Responses 路由上，模型还可以调用 [`listen_audio`](tools.md) 主动听取本地文件。长 PCM WAV 可按秒截取，只发送选中片段。MP3 仅支持整段。`--vision off` 关闭所有媒体输入和媒体工具。
- 其他 OpenAI 兼容接口须先确认网关支持。用 `--vision on --api-mode responses` 启用带 `audio_url` 的 `input_audio` 内容块和音频工具；用 `--vision on --api-mode chat` 仅发送用户附件。未验证路由的自动协议配合 `--vision on` 时，音频沿用 Chat。不要把模型名称当作网关能力保证。
- MP4、WebM 视频仍须 `--vision on` 和兼容 `video_url` 的 Chat 接口。自动协议遇到视频将为该请求选 Chat，强制 Responses 拒绝视频。不自动提取帧、转写或录音。

### 添加和复用图片

工作区图片可通过 `-i` 或 `--image` 添加多次。路径相对于 `-C` 指定的目录，沿用文件工具的路径保护。每条任务最多 4 张，每张最多 4 MiB。程序按文件标记识别 PNG、JPEG、WebP，不解码或转码。

```bash
miniagent -C ./project --provider deepseek --model deepseek-flash -i before.png -i after.png "比较两张截图"
miniagent --provider openai --model my-vision-model --vision on --no-save -i error.png "分析报错"
```

交互模式下先输入命令，再单独提交问题。

| 命令 | 操作 |
| --- | --- |
| `/image` | 查看媒体开关、音频通道和待发送数 |
| `/image ui/main.png` | 添加工作区文件 |
| `/image paste` | 获取本机剪贴板中的图片 |
| `/image screenshot` | 在本机桌面选择截图区域 |
| `/image clear` | 清空待发送列表 |
| `/image #1` | 再次附加当前会话中标记为「附件 #1」的整组媒体 |

空闲时的待发送列表供下一条新任务使用，`/continue` 沿用原任务的视频和尚未获得有效回复的图片、音频。增强终端运行中可使用 `/media 路径`、`/media paste`、`/media screenshot` 或 `/media #编号`，随下一条本窗口追加消息发送。同一轮的初始消息和追加消息合计最多 4 个附件。新建、清空、切换来源或恢复会话会清空待发送列表。任务结束后再次提问如需原附件，请按编号重新附加。

`--vision auto` 按模型名称选择图片能力。DeepSeek 默认仅为 Flash 开启，OpenAI 兼容来源为内置 GPT、Gemini 候选、`gemini-4-*`、`gemini-helium*`、`claude-opus-5-5*`、`claude-sonnet-5-5*` 及 GPT-4o、4.1、5、6 系列开启。实际能力取决于网关部署。确认其他模型支持后可指定 `--vision on`，禁用用 `--vision off`。接口拒绝图片时显示错误，不自动删图重发。格式见 [DeepSeek Responses](https://api-docs.deepseek.com/api/create-response/)、[DeepSeek Chat](https://api-docs.deepseek.com/api/create-chat-completion/) 和 [OpenAI 图片输入](https://developers.openai.com/api/docs/guides/images-vision)。

**注意隐私。** 用户附件原件及元数据会发送到所选模型接口。用户直接提交的图片与音频只随下一次工作请求发送。模型连续分批只用 `view_image` 看图时，为便于对比，同一工具图片最多可随连续 3 次工作请求发送，受[媒体预算](tools.md#媒体读取与本次附带)限制。失败重试可能重传。压缩和目标复核不带图片。图片退出窗口后不能假设服务端保留画面；复查时可用 `/media #编号` 重新附加，或让模型按需重读文件。视频仍会随同一任务的后续请求发送。请先遮盖敏感内容，程序不对像素做文字识别或脱敏。默认快照保存在当前存储分区的 `sessions/<会话编号>.media/`，不加密。手动清理会话时请一并删除对应附件目录。使用 `--no-save` 可避免持久化本次附件，截图和剪贴板工具可能短暂使用临时文件。不要将 `.miniagent/` 加入版本控制。

## 可选补丁语法约束

这是旧会话的兼容说明。当前编辑统一使用 `write_file`、`edit_file` 两个 JSON 函数，`--grammar on` 也不会恢复已退役的工具。旧记录可以查看，恢复会话不会重新执行编辑。遇到 `UNKNOWN_TOOL` 应改用[现行文件工具](tools.md#文件修改)。
