# MiniAgent

面向本地和远程 SSH 的轻量终端编程 Agent。Python 3.10+，使用 `prompt-toolkit` 提供终端交互，使用 `ruamel.yaml` 解析 Skill 元数据；仅提供 DeepSeek API 和指定 URL + API key 的 GPT API 两种来源。

官方 DeepSeek、OpenAI 和内置 CLIProxy 默认使用 Responses。其他兼容网关默认使用 Chat Completions。可通过 `/api chat` 切换协议，`/api auto` 恢复自动选择。两种协议共用工具执行和审批逻辑。

[工作区管理](docs/knowledge.md)支持 Skill、配置预设和可选的本地知识库。知识库默认关闭。

支持[本地图片和截图](docs/usage.md#图片输入)。可用 `miniagent --provider deepseek --model deepseek-flash -i error.png "解释这张截图"`，也可在交互模式输入 `/image paste` 后提交问题。图片原件会发送到所选模型接口。

浏览器模式运行 `miniagent web -C ./project`，打开终端打印的本机链接。支持会话恢复、流式回复、工具详情、逐次审批和附件预览。见[浏览器与集中存储](docs/usage.md#本地浏览器)。音视频发送需兼容 Chat 网关和 `--vision on`。

[联网搜索与网页读取](docs/usage.md#联网搜索与网页读取)默认使用自动模式，优先采用厂商搜索，回退到 Bing。实际调用时显示来源。用 `/search off` 保存关闭偏好，或用 `miniagent --no-search` 临时关闭。

## 快速开始

普通交互会话遇到断网、模型服务过载或临时限流会[自动重试](docs/usage.md#生命周期日志与请求重试)，无需开启目标模式。

需要模型在收尾时再核对一次验收条件，用[目标模式](docs/usage.md#目标模式)。例如输入 `/goal 修复导出失败，补回归测试，运行测试并列出结果`。模型会在收尾时复核目标并简述完成、继续或受阻的理由。用 `/goal` 查看进度，按 Esc 暂停，用 `/goal resume` 继续。

遇到需要用户决定的业务规则时，输入 `/clarify 给订单增加批量更新`，或用 `miniagent --clarify --max-questions 3 -p "给订单增加批量更新"`。先只读调查，必要时提问，再按原权限执行。见[需求澄清与实验依据](docs/clarification.md)。

Windows、Linux 和 macOS 均可在仓库根目录用 Python 3.10+（含 `venv`、`pip`）启动，无需安装 Make。首次启动自动创建 `.venv` 并安装增强终端依赖，随后运行当前源码。复用 `dist/wheels/` 的校验缓存，缓存缺失或损坏时从官方 PyPI 下载。

```powershell
python scripts/dev.py run
python scripts/dev.py run --ask -C "D:\My Project"
```

Linux/macOS 也可用等价的 `make` 或 `make run`。开发依赖安装和质量检查见[开发指南](docs/development.md#质量检查)。

```bash
make run
# 可选：启动时逐次审批，或指定目标目录
make run ARGS="--ask -C /path/to/project"
```

也可手动安装并启动：

```bash
python -m pip install -e .
python -m miniagent
# 原入口仍然可用
python agent.py
```

交互启动时，若上次保存的来源和地址有对应密钥，直接沿用上次的 API 和模型；否则显示选择菜单（显式指定连接参数时跳过）；启动后用 `/model` 选择模型，列表顶部可切换 API 来源和编辑网关地址；用 `/settings` 管理密钥与偏好。选择自动保存到用户目录，更新程序无需重新配置。API key 隐藏输入，可选择保存到用户目录或仅本次使用；密钥不会写入会话或传入子进程环境。具体路径与旧密钥文件迁移见 [使用指南](docs/usage.md#用户配置与密钥)。

```bash
# 在目标项目中运行
miniagent -C /path/to/project

# 一次任务，信任本次运行中的命令和文件修改
miniagent -C /path/to/project --trust -p "修复失败的测试并验证"

# 脚本读取 JSON Lines 事件，仅读文件
miniagent --json --read-only -p "检查入口和配置加载路径"

# 恢复当前项目的最近会话
miniagent --resume

# OpenAI 兼容 API（默认 CLIProxy）/ 内存会话
miniagent --provider openai --no-save

# 使用服务器上的 Claude 订阅
miniagent --provider openai --model claude-sonnet-5-5
```

OpenAI 兼容 API 默认使用 CLIProxy `https://124.221.221.10:8443/v1`，支持网关提供的 GPT、Claude 和 Gemini 模型，使用同一网关 API key。已保存的地址优先使用，可在启动菜单或命令行修改。Google 订阅配置见 [使用指南](docs/usage.md#google-ai-pro-模型)。

```bash
miniagent --provider openai --base-url https://your-server:8443/v1 --model your-model
```

隐藏输入 API key 后可选择长期保存或仅本次使用。`/model` 先选模型再选思考档位。可用 `/model 模型名称 high` 直接切换。已移除 ChatGPT 登录、账号标签和 OAuth 依赖。

## 分发到 Linux、Windows 和 Android Termux

主服务器完成[版本准备](docs/distribution.md#4-发布更新)且分发服务运行后，在干净的 `main` 上执行 `make deploy` 即可部署。命令自动读取版本，只读访问 Git。需要创建正式发布标签时使用 `make release VERSION=x.y.z`。检查前移到[提交阶段](docs/development.md#提交检查)，部署和发布不跑测试，额外试装核验可加 `VERIFY=1`。

已有正式包的主机可在项目目录启动分发服务：

```bash
python3 scripts/distribute.py --bind 0.0.0.0 --port 8765
```

新服务器只需 Python 3.10+，无需 Git、pip 或虚拟环境。将 `SERVER` 替换为分发机器地址：

```bash
curl -fsSL --connect-timeout 10 --max-time 15 http://SERVER:8765/install.sh | sh -s -- http://SERVER:8765 --add-to-path
export PATH="$HOME/.local/bin:$PATH"
miniagent -C /path/to/project
```

发布包约 630 KiB，附带纯 Python 终端依赖。重复安装命令即可升级；支持 wget、指定安装目录、离线构建和后台托管，见 [分发与安装](docs/distribution.md)。

Windows 在 PowerShell 中执行（需要 Python 3.10+，无需 sh 或管理员权限）。命令安装期间让 Python 直连下载服务器，结束后恢复原代理绕过设置；其他服务器请修改 `$server`：

```powershell
$server='http://124.221.221.10:8765'; $previousNoProxy=$env:NO_PROXY; try { $env:NO_PROXY=([uri]$server).Host; & ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing -TimeoutSec 15 "$server/install.ps1").Content)) -Url $server -AddToPath } finally { $env:NO_PROXY=$previousNoProxy }
miniagent -C "C:\path\to\project"
```

Android 使用 Termux 的 Python 环境运行同一发布包，无需 Ubuntu/proot。云服务器部署更新后，手机输入一行即可自动准备依赖并安装或升级：

```bash
curl -fsSL --connect-timeout 10 --max-time 15 http://124.221.221.10:8765/install-termux.sh | sh
```

完成后新开 Termux 会话，运行 `miniagent`。剪贴板还需安装与 Termux 同一渠道的 Termux:API Android 应用。完整步骤见 [Android / Termux](docs/distribution.md#android--termux)。手机真机验证仍待执行；不要求锁屏后持续运行。

## 能做什么

通过 [Agent Skills](docs/usage.md#agent-skills) 加载项目或个人工作流程。运行 `miniagent --list-skills` 查看，任务开头用 `$名称` 指定。内置 `$skill-creator` 和 `$skill-installer`，也可用 `miniagent skill --help` 查看无需模型的管理命令。

- 中间消息与最终答复分离；没有工具调用也可以继续执行，必需后台任务终态未返回时不能收尾。
- 文件列表、[字面与逐行正则搜索](docs/tools.md#文件读取与查找)、glob 过滤和分页读取，独立读取最多 4 路并行；整文件写入、单文件多处精确替换，审批后复查内容变化。
- 执行测试/构建，长命令自动返回任务 ID、等待式轮询、输出头尾保留、独立超时和取消。
- 工具失败返回明确错误码和恢复建议，区分审批拒绝、编辑冲突、命令失败及未知结果。
- 默认信任当前运行，可用 `--ask` 逐次确认或 `--read-only` 只读分析；确认模式下可记住本会话的完整命令，Ctrl+C 中断后继续输入。
- 默认 300k token 估算窗口，自动压缩阈值最高 256k，大工具结果按需分页；自动压缩较早上下文，保留完整档案。
- 首次对话后增量保存，恢复不重放历史命令。`miniagent --manager` 管理会话，同一 ID 支持多端查看、单端控制。
- [SSH 增强终端](docs/terminal.md#ssh-保活和空闲退出)默认每 15 秒检测终端往返，本机和 SSH 保持连接时均不会因空闲退出，默认断连等待 30 分钟后保存退出。
- 工具默认显示带颜色的摘要；Ctrl+T 切换完整参数、输出和 diff，执行中也可切换。
- 统一终端界面保留底部输入框；PgUp/PgDn 直接翻阅记录，输入光标和草稿保持不变，Ctrl+End 跟随最新输出。
- 输入 `/` 查看常用命令及当前可用的任务操作；`/resume` 管理会话，`/model` 切换来源和模型，`/settings` 管理密钥与偏好，`/shell` 临时打开本地终端，输入 `exit` 返回。`miniagent --help` 列出常用参数，`miniagent --help-all` 查看全部参数。
- 中英混合输入按字符边界移动和删除，支持多行及粘贴；`--plain` 保留普通终端模式。

默认使用 `trust` 模式，文件修改和命令执行无需逐次批准，仍显示修改或命令预览；`--trust` 可显式指定相同模式。需要每次确认时使用 `--ask`，仅分析时使用 `--read-only`；权限选择只作用于当前运行。`create_file` 可在工作区外新建文件，保留审批和防覆盖检查。Shell 使用当前用户权限。本阶段不提供交互式子进程 stdin/PTY 或安全沙箱；多个会话可以在同一目录并行工作，内置文件工具加锁提交，Shell 和外部编辑器独立写入。

## 文档与开发

- [Agent 开发入口](AGENTS.md)：项目约定、任务导航和按需阅读入口。
- [文档索引](docs/README.md)：文档分工与使用、维护路径。
- [工程与文档规范](docs/standards.md)：复杂度、阅读成本、检查与例外。
- 可独立复用的架构准则：[轻量软件项目](docs/project-architecture.md) · [大型软件项目](docs/large-project-architecture.md)。
- [开发指南](docs/development.md)：本地开发、验证和文档维护规则。
- [使用指南](docs/usage.md)：安装、密钥、模型、输入、恢复和排错。
- [终端交互](docs/terminal.md)：摘要/详情、快捷键、中文编辑及 Codex 源码参考。
- [分发与安装](docs/distribution.md)：标准库分发服务、Linux/Windows/Termux 安装、更新和离线使用。
- [架构](docs/architecture.md)：上下文、Agent 循环、检查点与权限边界。
- [工具参考](docs/tools.md)：参数、分页、文件编辑及执行限制。
- [验收记录](docs/validation.md)：自动测试与真实 API 验证。

```bash
python scripts/dev.py test-changed  # 按未提交改动选择测试
python scripts/dev.py test-changed --base main --list  # 在功能分支上预览受影响的测试
python scripts/dev.py test          # 快速集（同 test-fast），默认 2 线程调度独立解释器
python scripts/dev.py check         # 提交检查：复杂度、Ruff 和快速集
python scripts/dev.py check-full    # 可选：静态检查和完整回归
python scripts/dev.py test-full --jobs 1  # 原生串行完整回归
python scripts/dev.py test-profile  # 串行完整回归并统计慢项
```

源码集中于 `miniagent/`；`agent.py` 保留兼容入口。会话按工作目录隔离，集中保存在用户状态目录下的 `workspaces/<目录名-摘要>/sessions/`，由 JSON 检查点和 JSONL 增量组成。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
