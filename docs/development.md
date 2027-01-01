# 开发指南

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

## 本地开发

需要 Python 3.10+。在仓库根目录安装当前源码：

在仓库根目录执行 `python scripts/dev.py run`，或使用 `make`、`make run`。两种入口共用 [scripts/dev.py](../scripts/dev.py)，首次启动自动准备 `.venv`、安装增强终端依赖并启动当前源码。安装复用分发构建的 `dist/wheels/` 校验缓存，缓存缺失或损坏时从官方 PyPI 下载，再通过 pip 离线安装固定版本。启动保留终端输入输出，不默认启用 `--plain`。

Python 入口使用当前解释器创建环境。指定路径可用 `python scripts/dev.py --venv ".venv-alt" run --ask -C "my project"`，或设置环境变量 `VENV`。相对路径以仓库根目录为基准。Make 入口支持 `PYTHON`、`VENV` 和 `ARGS`，例如 `make run PYTHON=python3 VENV=.venv-alt ARGS="--ask"`。

```bash
python -m pip install -e .
python -m miniagent --help
```

建议使用虚拟环境。模型和密钥配置见 [使用指南](usage.md)，构建发布包见 [分发与安装](distribution.md)。自动测试使用临时目录和模拟响应，不需要真实 API key。HTTP 连接复用测试会在回环地址的临时端口启动服务。真实模型、分发服务器和联网安装流程按任务手动验证。

## 修改流程

1. 从 [AGENTS.md](../AGENTS.md) 按任务找到相关专题，再阅读实现与已有测试。
2. 在现有模块责任内完成修改，保持核心循环可追踪。模块分工与行为边界见 [架构](architecture.md)。
3. 行为变化补充或调整相关测试，尤其注意工具调用结果配对、审批、密钥脱敏、编辑冲突和恢复不重放。
4. 更新对应文档，提交时检查静态质量、快速测试和相关专项；交付时说明实际结果及未验证范围。部署和发布不重复跑测试。

## 提示词维护原则

不要为每个历史问题永久追加一条系统指令。先复现并定位责任：

1. 能由程序确定的权限、状态和完成条件由运行时检查；协议标记留在适配层。
2. 调用格式、参数与分页写入工具定义；特定失败和罕见返回值的解释放在当次结果中，例如 `next_action`。检查现行函数与旧会话回放路径。
3. `MiniAgent features` 仅在 `read_skill` 可见时提供一句 Skill 使用指导。工具开关不自动成为新增指令的理由；特定领域的工作方法优先放在 Skill 中。`prompts.py` 保留旧标题映射以兼容历史提示词对照。
4. 只有跨任务的行为原则进入常驻指令。说明失败证据、已有规则为何不足，并优先合并或替换。不能把权限保障移交给提示词。

对比修改前后的内置指令和含工具定义的固定请求预算（`/usage` 非交互输出的「预算」部分），避免只把开销搬到 schema。完整 `instructions.md`（含可选章节）限一屏：最多 24 行、每行 80 字符、估算 500 token。新增条目先对照[保留理由](architecture.md#指令与工具说明)，优先替换；调整上限需说明原因。覆盖工具切换、项目指令保留、阶段控制和错误恢复。估算不等于计费，真实任务还需比较完成率、工具调用、缓存、延迟和失败样例。

### 提示词 A/B（POSIX，本机运行）

从仓库根目录用 `.venv/bin/python -m scripts.benchmark_prompts` 核对基线与工作树的全文估算，不加载凭据、不发请求。默认基线 `8396d62`，可用 `--baseline` 指定本地可信提交哈希。仅用 `git show` 读取旧版 `instructions.md`，不运行历史代码。两组使用当前运行时、相同工具和动态筛选，不加载用户或项目指令；这不是新旧版本整包对比。

以下命令会**产生真实用量**。由本机用户在可信终端按需启动；程序通过 MiniAgent 接口加载对应默认端点已保存的凭据，不迁移旧文件，不需要传入密钥。`openai` 使用项目内置兼容端点，不跟随个人自定义地址。可用 `--model` 选择该端点的模型。

```sh
.venv/bin/python -m scripts.benchmark_prompts --live --provider deepseek
.venv/bin/python -m scripts.benchmark_prompts --live --provider openai
```

每组使用独立临时目录、合成数据与不保存的会话，先只读搜索，再诊断、修改两文件并验证。`--extended` 增加第三步：外部重置文件后制造编辑冲突、重读两文件、修正并验证后台任务终态。只接受固定的 `verify` 命令并映射到预设检查，不将模型生成的命令交给 Shell。每任务最多 9 轮，单次输出上限 4,096。`--pairs` 支持 1–20 对，默认一对，多对交替先后顺序。`--max-total-tokens` 默认 150,000，按单次运行跨组累计输入与输出；请求前估算预留、返回后按上报值扣减，缺失输入或输出用量则阻止下一次请求。估算误差和协议重试意味着这不是硬性账单上限。

### A/B 结果、费用与一次性授权

结果首行为 JSON，其后是 Markdown 表格。`failures` 列出失败检查，`sequence` 只含白名单工具名（其余为 `other`），不输出参数、回复、工具正文或认证信息。`format_ok` 单独记录原格式要求；数值匹配允许空格、冒号和 Markdown 表格，不等于任意自然语言理解。`cached`、`reasoning` 缺失为 `null`，不是零；`requests` 为成功返回的逻辑请求，`calls` 含自动轮询。失败或预算中断时退出码非零，已返回的用量仍计入 `total` 和 `by_variant`。`matched` 和 `change_percent` 仅比较双方全部任务通过的配对（新版相对旧版）。单次对照不能证明普遍的性能差异。

可传 `--rates 命中价 未命中价 输出价`，按人民币/百万 tokens 计算估算费用。示例 `--rates 0.02 1 4` 仅演示参数顺序，请按测试时段和模型自行核对。缺单价或用量时费用为 `null`，不重复计费推理 tokens。费用不代表账单，也不限制扣款。

需要 Agent 代收结果时，本机用户先在可信终端固定参数并授权一次：

```sh
.venv/bin/python -m scripts.benchmark_prompts --live --serve-once --pairs 2 --extended --rates 0.02 1 4
```

看到等待提示后，Agent 在相同系统账号和临时目录环境执行 `.venv/bin/python -m scripts.benchmark_prompts --collect`。服务端启动时固定提示词和参数，等待最多 600 秒。通过权限为 0700 的私有目录内的 Unix socket 接收一次触发，随即撤下入口；仅服务端使用已有认证，客户端不能指定请求内容、端点或预算。该入口按系统账号隔离，不防同账号其他进程抢先触发，勿在共享账号上使用。未触发可按 Ctrl+C 取消；触发后断开客户端不保证停止计费。普通离线预检和直接 `--live` 均不启动监听。

## 发布

日常调试用 `python scripts/dev.py run`、`make` 或 `python -m miniagent`。开发包用 `python3 scripts/build_release.py` 生成到 `dist/preview/`，不要用开发包替换服务器的已安装命令。合入 main 并按[分发指南](distribution.md#4-发布更新)准备版本后，使用 `make deploy` 部署。需要创建 Git 标签时用 `make release VERSION=x.y.z`，回滚用 `make rollback VERSION=x.y.z`。

## 验证

日常先运行 `python scripts/dev.py test`（与 `test-fast` 相同）。快速集保留 Goal、配置、工具协议、读取快照、开发与发布脚本，以及核心循环和 CLI 权限等代表用例。真实终端、Shell、安装器等耗时集成测试仍在完整集中，不删除用例。默认快速集不代表完整回归。

`test`、`test-fast`、`test-changed`、`test-full`、`check`、`check-full` 默认由两个线程调度独立解释器，按模块分组，避免共享环境变量、进程级补丁和用例夹具。实际工作进程接回测试在其余组结束后单独运行。输出按组排列，每组保留 unittest 摘要和错误；任一组失败即返回非零，不自动重试。用 `--jobs 1` 串行复核，或通过 `TEST_JOBS` 设置 1–8 个线程，命令行优先。例如 `make test-full ARGS="--jobs 3"`。`test-full --jobs 1` 使用原生 `unittest discover -s tests -q`，并行完整集按 `tests/test*.py` 分组；有测试子包时退回原生发现。

按需用 `python scripts/dev.py test-changed --list` 预览，去掉 `--list` 执行。它合并相对 `HEAD` 的工作树改动和未忽略的新文件，按 [scripts/dev.py](../scripts/dev.py) 中的 `RELATED` 选择测试，直接加入改动的 `tests/test_*.py`，去重后打印实际选择。

用 `--base` 把已提交的改动也算进来。命令从指定版本与 `HEAD` 的共同祖先比较到当前工作树，包含暂存、未暂存和未忽略的新文件。基准分支独有的后续提交不会影响选择。无共同祖先或版本无效时回退到全量。加 `--list` 只预览选择，全量显示为 `full suite`。

```bash
python scripts/dev.py test-changed --base HEAD~1 --list
python scripts/dev.py test-changed --base main
```

- 没有改动或只改了说明文档时，运行快速集。版本号、打包、配置和菜单改动有专项映射。
- 遇到未映射的源码、共享测试辅助文件、删除的测试或 Git 不可用时，回退到完整回归。增加常用映射时，同步检查相关模块及 `tests/test_dev.py`。
- 需要完整验收时可显式运行 `python scripts/dev.py check-full`，不作为部署和发布前置步骤。

用 `python scripts/dev.py test-profile` 串行跑一次完整回归，列出最慢的 20 项、各模块累计用时和当前测试解释器观察到的 `subprocess.Popen` 调用数。总耗时包含发现测试，模块耗时仅累加各用例（含单项准备与清理）。进程计数从测试运行开始，不追踪孙进程或记录命令参数。仅在整轮通过时，将总秒数写入已忽略的 `tmp/test-profile-*.json`，按平台和 Python 主次版本保留最近 5 次，显示中位数和总体标准差。比较时注意测试数量、跳过项及系统负载。

排查偶发失败时可复制慢项列表中的完整名称，或指定一个或多个模块。每轮启动新解释器，默认 5 轮，首个失败轮次结束后保留退出码并停止。常规回归不会自动重试。

```bash
python scripts/dev.py test-repeat --count 5 tests.test_terminal_selection.TerminalSelectionTests.test_ssh_split_and_modified_page_keys
make test-repeat ARGS="--count 3 tests.test_goals"
```

已知受影响的模块时也可以直接运行单个文件，例如修改会话逻辑时可用以下命令。

```bash
python -m unittest discover -s tests -p "test_sessions.py" -q
```

### 提交检查

首次准备开发环境后，可以在本仓库启用版本管理的 Git 钩子（已配置其他钩子时先整合，不要直接覆盖）：

```bash
git config --local core.hooksPath .githooks
```

[pre-commit](../.githooks/pre-commit) 在提交时执行 `git diff --cached --check` 和 `python scripts/dev.py check`，失败会阻止提交。默认使用 `.venv`，可通过 `VENV` 指定环境。静态检查和测试读取工作树，部分暂存时注意未暂存内容也会参与检查。未启用钩子时手动执行这两步。提交前另用 `git diff --check` 检查未暂存内容。已检查的同一份改动无需在部署时重复测试。

GitHub Actions 对分支推送和 PR 执行静态检查、快速集和入口检查。推送标签不触发；手动运行 Tests 工作流可执行跨平台完整回归。

运行常规回归时使用 `-q`，减少逐项输出并保留测试摘要和失败详情。需要查看每项测试名称时使用 `-v`。

继承 `StorageCase` 的用例将会话和用户配置分别放在临时目录中，覆盖 `MINIAGENT_HOME`、`LOCALAPPDATA` 和 `XDG_CONFIG_HOME`。验证轮询、输出和回合状态时，使用 [python_commands](../tests/process_fixtures.py) 在当前用例内登记 Python 命令，直接启动真实解释器，仍经过审批、进程管理、输出收集和清理。验证 Shell 编码、退出码传递和 Shell 退出后的子进程清理时，保留实际 Shell 路径。

本地浏览器仅有限支持，不要求与终端功能同步。浏览器专属测试集中在 `tests/browser_checks.py`，不参与默认 `unittest discover`、`test`、`check` 和 `coverage` 的测试执行。修改浏览器适配层时按需运行 `make test-browser`。完整集保留共享会话、存储、知识库、网络工具与发布包资源检查，不以浏览器作为通用测试环境。

仅修改文档时检查相对链接、命令与当前实现的一致性，以及 `git diff --check`。真实 API 验证按任务需要执行；记录 provider/model、环境、操作和结果，不记录密钥。既有验收证据见 [验收记录](validation.md)，其中的版本结果是历史记录。

API 阻塞读取取消测试需要本地 socket pair 和 `socket.shutdown`。测试先直接探测环境能力；仅在操作系统返回 `EPERM` / `EACCES` 时明确跳过相关测试，表示执行沙箱的权限限制，不表示 MiniAgent 取消功能有错误。其他异常仍报错；正常开发和 CI 环境继续执行完整取消断言，不能因取消断言失败而自动跳过。

## 文档维护

| 修改内容 | 同步更新 |
| --- | --- |
| 启动、配置、交互命令 | [使用指南](usage.md)；快速开始变化时更新 [仓库首页](../README.md) |
| 核心循环、上下文、会话、权限边界 | [架构](architecture.md) |
| 工具 schema、参数、编辑或执行行为 | [工具参考](tools.md) |
| 输入、快捷键、渲染、审批界面 | [终端交互](terminal.md) |
| 构建、安装、发布流程 | [分发与安装](distribution.md) |
| 新的版本验收或真实验证 | [验收记录](validation.md)，写明日期、环境和局限 |
| 文档新增、移除、重命名或职责改变 | [文档索引](README.md)、[AGENTS.md](../AGENTS.md) 和引用该页面的链接 |

详细说明放在对应专题，其他页面通过相对链接引用，避免多处复制容易过期的参数表或验证数字。新专题加入索引，并提供返回索引、仓库首页和 Agent 入口的链接。

`AGENTS.md` 是开发指令，`miniagent/prompts/instructions.md` 是内置运行指令，`docs/` 是按需读取的说明；三者的用途不同。文档链接不会自动注入模型上下文，加载行为见 [架构](architecture.md#一轮任务)。

## 质量检查

Windows 直接运行 `python scripts/dev.py dev` 安装开发依赖，再运行 `python scripts/dev.py check`。无需激活虚拟环境或安装 Make。Linux/macOS 也可使用下表任一入口。脚本自动选择环境中的 `Scripts/python.exe` 或 `bin/python`。检查不自动安装依赖，任一步失败即停止，Python 入口返回失败命令的退出码。发布包不包含开发工具。

| Python 入口 | Make 入口 | 任务 |
| --- | --- | --- |
| `python scripts/dev.py run` | `make run` | 准备终端依赖，启动当前源码 |
| `python scripts/dev.py install` | `make install` | 安装或刷新终端依赖 |
| `python scripts/dev.py dev` | `make dev` | 准备终端依赖并以可编辑模式安装项目及开发依赖 |
| `python scripts/dev.py check` | `make check` | 提交检查：静态门禁、增量审计和快速集 |
| `python scripts/dev.py check-full` | `make check-full` | 可选：相同静态检查和完整回归 |
| `python scripts/dev.py check-docs` | `make check-docs` | UTF-8、相对链接、章节和索引 |
| `python scripts/dev.py audit` | `make audit` | 规模、函数与章节阅读成本；可加 `--changed`（Make 用 `ARGS=--changed`） |
| `python scripts/dev.py complexity` | `make complexity` | 检查复杂度基线 |
| `python scripts/dev.py test-changed` | `make test-changed` | 按改动选择测试，可加 `--base` 和 `--list`，Make 用 `ARGS="--base main --list"` |
| `python scripts/dev.py test-profile` | `make test-profile` | 串行分析完整回归耗时和子进程启动次数 |
| `python scripts/dev.py test-repeat tests.test_goals` | `make test-repeat ARGS=tests.test_goals` | 重复指定测试，失败即停 |
| `python scripts/dev.py test-fast` | `make test-fast` | 运行固定的核心回归子集 |
| `python scripts/dev.py test` | `make test` | 默认执行快速集，与 `test-fast` 相同 |
| `python scripts/dev.py test-full` | `make test-full` | 可选：完整回归 |
| `python scripts/dev.py test-browser` | `make test-browser` | 单独执行本地浏览器测试 |
| `python scripts/dev.py coverage` | `make coverage` | 串行执行完整回归并输出覆盖率 |

Windows 排查编码问题时，可在已激活的虚拟环境中用 `python -c "import sys; print(sys.version, sys.stdout.encoding)"` 确认输出编码，再用 `python -X utf8 -m unittest discover -s tests -q` 复测。

- `check` 依次运行核心复杂度、`python -m ruff check miniagent scripts tests experiments agent.py`、`python -m scripts.audit --changed` 和快速集。文档与测试文件大小始终全量检查；[审计范围与例外规则](standards.md)区分硬门禁和非阻塞提醒。
- `make coverage` 等价于 `python -m coverage run -m unittest discover -s tests -q` 后执行 `python -m coverage report`，报告包含分支。根据未覆盖的行为补测试，不以拆短函数代替验证。

## 编辑回放与离线统计

当前编辑使用 JSON 函数，开发环境无需 Lark。可用以下命令检查现行工具、旧消息兼容和离线统计。

```bash
.venv/bin/python -m unittest tests.test_tool_protocol tests.test_patch_recovery tests.test_responses_custom_tools tests.test_turn_lifecycle -q
.venv/bin/python scripts/analyze_tool_traces.py tests/fixtures/tool_traces/patch_empty_id.json
```

统计脚本只读命令行指定的已脱敏 JSON，可同时给出多个文件。要求每个文件包含完整的 `messages` 与成对的工具调用和结果，不自动加载增量日志，不执行工具，不输出参数、路径或正文。输入 token 和输出 token 取自可用的会话累计值。不要提交真实会话。

按用户消息划分任务，连续失败到首次成功视为一次恢复序列。首次成功率的分母是首次成功次数加失败序列数，恢复率的分母是失败序列数。各错误率按编辑调用数计算，分母为零时返回 null。重发量统计失败后下一次编辑中的补丁字符数。每次失败到下次编辑前最多记录一个 Shell 候选，候选率以失败调用数为分母。格式或协议错误后读取文件只记录候选次数。跨文件切换和同轮独立意图可能干扰统计，需人工复核。

可复测的任务包括单文件、三文件、五万行以上文件的 60 块修改、转义字符、Makefile 和脚本、重复上下文、审批期间并发写入、局部修复和会话重开。对照实验应固定模型、推理强度、权限、初始内容和任务，分别记录请求次数、用量、耗时和逐字节结果。合成回放不用于推算模型实际成功率。
