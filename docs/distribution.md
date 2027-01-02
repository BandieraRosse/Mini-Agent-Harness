# 分发与服务器安装

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

运行分发服务和使用客户端均只要求 **Python 3.10+ 标准安装**。使用端无需 Git、pip、虚拟环境或编译器。发布包根目录包含项目的 [MIT 许可证](../LICENSE)，并附带纯 Python 的 `prompt-toolkit`、`wcwidth`、`ruamel.yaml` 及其许可证，保留完整终端交互。


## 1. 启动分发服务

以下命令仅用于在本机预览开发包，正式发布见[发布更新](#4-发布更新)。

```bash
python3 scripts/distribute.py --build --port 8766
```

第一次构建需要访问 PyPI，下载固定版本的三个纯 Python wheel 并校验 SHA-256；不调用 pip、不安装到系统环境。依赖缓存在项目的 `dist/wheels/`，后续 `--build` 校验本地摘要后直接复用，不再联网。缺失、损坏或不完整的缓存会重新下载；依赖版本变化只下载缺少的新版本。构建时显示下载、缓存命中及完成进度。预览文件位于 `dist/preview/`，服务默认监听 `127.0.0.1`。

正式服务从 `dist/releases/` 读取已发布的清单和压缩包。迁移时同时保留 history 目录、对应提交和已有 Git 标签。已有正式包的主机可直接启动服务：

```bash
python3 scripts/distribute.py --bind 0.0.0.0 --port 8765
```

服务只提供 `/install.sh`、`/install-termux.sh`、`/install.ps1`、`/install.py`、`/manifest.json` 和当前发布包，根路径显示 Linux、Windows 和 Termux 安装命令。项目文件、密钥、会话和目录列表不会作为下载内容提供。服务是公开下载服务，不带登录；在公网使用时，可放在已有 HTTPS 反向代理后，客户端填写对应 HTTPS 地址。

## 2. 新 Linux 服务器安装

把下面的 `SERVER` 换成分发机器的地址：

```bash
curl -fsSL --connect-timeout 10 --max-time 15 http://SERVER:8765/install.sh | sh -s -- http://SERVER:8765 --add-to-path
```

也可以使用 wget：

```bash
wget -T 15 -t 1 -O- http://SERVER:8765/install.sh | sh -s -- http://SERVER:8765 --add-to-path
```

下载发布包和 PyPI 依赖时，交互终端每约 0.2 秒刷新进度、近期速度和预计剩余时间。大小未知时显示已下载量、速度和耗时。重定向日志只保留阶段、卡顿、重试和结果。按 Ctrl+C 可取消下载。程序内更新直连，独立安装和 PyPI 下载沿用系统代理设置。

每个文件从连接到收到响应头最多等待 10 秒，读取时连续 15 秒无数据则中止本次尝试。等待 3 秒会提示卡顿。临时网络故障最多重试两次，分别等待 1 秒和 3 秒，从头下载，单文件含重试最多 120 秒。启动时的静默更新检查限时 2 秒，不重试。引导脚本单独下载 `install.py`，限时 15 秒。

安装器使用系统 Python 下载和解包，校验发布包大小与 SHA-256，预编译 `.pyc` 字节码缓存，再创建启动命令。默认路径：

| 内容 | 路径 |
| --- | --- |
| 程序及依赖 | `~/.local/share/miniagent/releases/<版本>-<摘要>/` |
| 启动命令 | `~/.local/bin/miniagent`、`~/.local/bin/ma` |
| 项目会话 | [用户状态目录](usage.md#集中存储)下的 `workspaces/<目录名-摘要>/sessions/` |

从 0.6.61 起，官方安装器还创建 `ma`（Windows 为 `ma.cmd`）。若目标已被其他程序占用或首次创建时在 PATH 找到同名命令，则提示并跳过快捷入口。旧版内置更新器只写入原命令。升级到 0.6.63 或以上，重启 `miniagent` 进入终端即可离线补齐或同步受管的 `ma`，即使指定 `--no-update-check` 也生效。若目录不可写或存在冲突，会静默跳过。pip 安装由包管理器生成两个入口，建议使用独立虚拟环境以免重名。Shell 别名或函数需自行检查。

`--add-to-path` 向 `~/.profile` 以及当前 Bash/Zsh 的配置文件追加一个 PATH 块，重复执行不重复添加。写入前先检查该文件：已有 `PATH=` 设置包含同一目录（含 `~/`、`$HOME`、`${HOME}`、加引号、尾部斜杠等写法）或旧版安装器追加的行时，不再写入。块本身先判断当前 PATH 是否已有该目录，因此 `.profile` 与 `.bashrc` 被依次读取也只会出现一次；追加时持有文件锁，同时运行两个安装命令也只写入一块。新终端会自动生效；当前终端执行：

```bash
export PATH="$HOME/.local/bin:$PATH"
miniagent -C /path/to/project
```

启动后使用 `/model` 选择 API 来源、编辑网关地址或切换模型，使用 `/settings` 隐藏输入 API key。来源和模型保存于用户配置目录，key 可选择保存或仅本次使用；目录与安装版本分开，升级后仍然有效，详见 [用户配置与密钥](usage.md#用户配置与密钥)。分发包不带用户配置或密钥，安装器不询问或保存密钥。

可指定路径，或在有多个 Python 时指定解释器：

```bash
curl -fsSL --connect-timeout 10 --max-time 15 http://SERVER:8765/install.sh -o install-miniagent.sh
PYTHON=/usr/bin/python3.11 sh install-miniagent.sh http://SERVER:8765 \
  --prefix "$HOME/apps/miniagent" --bin-dir "$HOME/bin" --add-to-path
```

安装命令会保留实际使用的解释器路径。未传 `--add-to-path` 时不修改 Shell 配置，会打印当前终端的 PATH 命令。Python 低于 3.10 会提示退出，不自动升级系统 Python。

### Android / Termux

同一条安装命令也用于更新，保留用户配置和项目会话；更新后退出旧 MiniAgent 并重新启动。需要升级 Termux 软件包时会提示此步骤可能较慢；重定向输出、`TERM=dumb` 或设置 `NO_COLOR` 时使用无色文字。

云服务器部署完成后，在手机 Termux 输入这一行即可安装或升级（默认分发端口 8765）：

```bash
curl -fsSL --connect-timeout 10 --max-time 15 http://124.221.221.10:8765/install-termux.sh | sh
```

专用入口会先检查可运行的 Python 3.10+（`python3` 或 `python`）和 curl。两者可用时，日常升级不运行任何 `dpkg` 或 `apt` 命令。安装器先读取 manifest；如果已安装的发布目录有匹配的完整 SHA-256 标记和所需入口文件，就复用该目录并更新启动器，不下载压缩包。新摘要（即使版本号相同）仍按原流程下载并校验；发现已有同名目录不符合校验条件时会报错，不覆盖目录。

缺少运行环境时，入口会更新软件包索引、完整升级已有 Termux 包，并只安装缺少的 Python/curl。若尚未安装 curl，以致无法下载入口脚本，先执行 `apt update && apt full-upgrade && apt install curl`。主动维护系统可在默认服务器下执行：

```sh
curl -fsSL --connect-timeout 10 --max-time 15 http://124.221.221.10:8765/install-termux.sh | sh -s -- --full-upgrade
```

使用其他分发服务器时，将地址作为第一个参数，例如 `curl -fsSL --connect-timeout 10 --max-time 15 https://example.com/install-termux.sh | sh -s -- https://example.com --full-upgrade`；日常更新省略 `--full-upgrade`。完成后新开一个 Termux 会话，输入 `miniagent` 启动；首次运行再配置模型和密钥。

### Termux 依赖故障与非交互恢复

若出现 `CANNOT LINK EXECUTABLE "curl": cannot locate symbol "SSL_..."`，说明 libcurl 与实际加载的 OpenSSL 库不匹配，常见于部分升级。先直接用 apt 修复，避免 pkg 的镜像检查调用已失效的 curl：

```bash
apt update
apt full-upgrade
curl --version
```

每步成功后再执行下一步。若完整升级后仍报相同错误，执行 `apt install --reinstall openssl libcurl curl`，再检查 `curl --version`。若 apt 报错，应保留完整输出排查软件源或依赖，不能继续安装。恢复后重新运行安装命令，无需清空 Termux 数据。此流程尚未在 Android 真机验证。

一行安装通过管道运行，包操作不能等待键盘输入。仅在缺少运行环境或显式传入 `--full-upgrade` 时，入口才先用 `dpkg --force-confold --configure --pending` 恢复未完成的配置，再执行完整升级和依赖安装；这些步骤设置非交互模式，并向 dpkg 传递保留已有配置文件的选项，避免 `openssl.cnf` 冲突导致 `end of file on stdin at conffile prompt`。发生该错误后，只要 curl 能启动，即可使用 `--full-upgrade` 重新执行安装命令恢复。若 curl 也无法启动，先手动执行 `dpkg --force-confold --configure --pending`，再执行上面的 apt 恢复步骤。其他包错误会停止安装，需根据输出排查。

### Termux 手动安装与依赖

Android 适配目标是 Termux 中的 Python 3.10+ 终端环境，无需 root、Ubuntu/proot 或编译器。发布包附带纯 Python 依赖，可复用 Linux 安装器。安装和项目目录放在 Termux 私有 HOME 下；文件创建优先使用硬链接，Python 缺少该接口或文件系统不支持时回退为独占创建，仍避免覆盖已有文件；回退期间可能读到未完成内容。共享存储的权限及其他文件系统能力仍需实际验证。

1. 按 [Termux 官方安装说明](https://github.com/termux/termux-app#installation) 安装 Termux；需要复制到手机系统剪贴板时，同时安装 [Termux:API Android 应用](https://github.com/termux/termux-api)。两者必须来自同一渠道（例如都来自 F-Droid），避免签名不兼容；终端内的命令包不能代替 Android 应用。
2. 如需手动准备 MiniAgent 的运行环境，在 Termux 安装 Python 和下载工具：

```bash
apt update
apt full-upgrade
apt install python curl
python --version
```

剪贴板集成是可选功能；装好第 1 步所述的同来源 Android 应用后，再运行 `apt install termux-api`。

3. 若要绕过 Termux 专用入口手动安装，使用以下通用命令。将 `http://SERVER:8765` 换成实际分发地址；若分发服务配置 HTTPS，使用对应的 HTTPS 地址：

```bash
server='http://SERVER:8765'
curl -fsSL --connect-timeout 10 --max-time 15 "$server/install.sh" -o "$HOME/install-miniagent.sh"
sh "$HOME/install-miniagent.sh" "$server" --add-to-path
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$HOME/projects/demo"
miniagent -C "$HOME/projects/demo"
```

默认安装到 `~/.local/share/miniagent`，启动器在 `~/.local/bin/miniagent`，无需修改 Termux 系统目录。使用 `/model` 选择 API 来源和模型，使用 `/settings` 配置密钥；分发下载地址与模型 API 地址是两个独立配置。项目也可通过可选的 `pkg install git` 后克隆到 `~/projects/`。源码用户在仓库根目录安装依赖后，可用 `python -m miniagent` 启动。

### Termux 剪贴板排查与升级

剪贴板可先独立检查：

```bash
printf '%s' 'MiniAgent 中文复制测试' | termux-clipboard-set
```

到手机其他应用粘贴确认内容；MiniAgent 中选中文字后 Ctrl+C 触发复制。手机粘贴到输入框由 Termux 处理。若命令不可用，检查 Android 应用与命令包是否都已安装、来源是否一致；MiniAgent 调用失败或超时会回退 OSC 52，实际效果取决于终端。手机键盘缺少 Ctrl/Esc 时可使用 Termux 的扩展按键；中文输入或显示异常时可先用 `miniagent --plain -C "$HOME/projects/demo"` 排查。

日常升级使用 [Termux 专用入口](#android--termux)，然后退出旧 MiniAgent 再启动。用户配置和项目会话保留；可用 `miniagent -C "$HOME/projects/demo" --resume` 恢复会话。安装时使用的 Python 路径写入启动器，Python 环境移动或重装后应重新安装 MiniAgent。

安装器生成的启动脚本使用安装时 PATH 中的 `sh` 绝对路径，找不到时回退 `/bin/sh`。`install.sh` 应显式通过 `sh` 运行，避免其静态 shebang 对 Android 系统路径的依赖。Windows 安装行为不变。

目前完成路径和剪贴板命令适配与模拟测试，尚未完成 Android 真机验收。手机上需验证：启动及中文输入、文件创建和替换、命令输出、后台任务轮询、超时和取消后的子进程清理、真实 API 连接取消，以及剪贴板复制。Termux:API 配置见[终端交互](terminal.md)。锁屏后持续运行不属于支持要求。

## 3. Windows 一键安装

Windows PowerShell 5.1 或 PowerShell 7 中执行；使用其他分发机器时修改 `$server`：

```powershell
$server='http://124.221.221.10:8765'; $previousNoProxy=$env:NO_PROXY; try { $env:NO_PROXY=([uri]$server).Host; & ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing -TimeoutSec 15 "$server/install.ps1").Content)) -Url $server -AddToPath } finally { $env:NO_PROXY=$previousNoProxy }
miniagent -C "C:\path\to\project"
```

命令临时设置 `NO_PROXY`，让 Python 直连分发服务器，避免失效的 Windows 代理导致 `urlopen error [WinError 10061]`；无论安装成功或失败，结束时都会恢复原值，不修改系统代理。需要通过代理访问分发服务器时，应移除这层临时设置并使用可用代理。

需要已安装 Python 3.10+，无需 sh、Git、pip 或管理员权限。入口依次检测 `py -3`、`python`、`python3`；也可用 `$env:PYTHON` 指定解释器完整路径。下载发布包后与 Linux 共用大小、SHA-256 校验及解包流程。

程序及依赖默认位于 `%LOCALAPPDATA%\MiniAgent\releases\<版本>-<摘要>\`，启动命令为 `%LOCALAPPDATA%\MiniAgent\bin\miniagent.cmd`，保留安装时使用的 Python 解释器。`-AddToPath` 将命令目录加入用户 PATH，保留原有内容且重复执行不重复添加，同时更新当前 PowerShell 的 PATH。已有终端窗口仍需重新打开或手动更新 PATH；部分终端宿主需退出并重新启动。启动后用 `/model` 选择 API 来源和模型，用 `/settings` 配置密钥。配置与安装版本分开保存。

自定义安装和启动命令目录：

```powershell
$previousNoProxy=$env:NO_PROXY; try { $env:NO_PROXY=([uri]$server).Host; & ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing -TimeoutSec 15 "$server/install.ps1").Content)) -Url $server -Prefix "$env:USERPROFILE\apps\MiniAgent" -BinDir "$env:USERPROFILE\bin" -AddToPath } finally { $env:NO_PROXY=$previousNoProxy }
```

不传 `-AddToPath` 时不修改用户 PATH，安装器打印当前 PowerShell 的设置命令。直接运行 `install.py` 也支持 Windows，参数为 `--prefix`、`--bin-dir`、`--add-to-path`；子进程无法修改当前 PowerShell 的环境，需执行其打印的 PATH 命令。

已有分发服务需更新服务器上的 `scripts/` 并重启服务，才能开放新增的 `/install.ps1` 路由；仅重建发布包不会更新运行中的路由代码。

## 4. 发布更新

通过分发安装器安装的便携版每次交互启动时都会在后台直连 `http://124.221.221.10:8765` 检查更新（超时 10 秒），不等待检查完成即可使用。发现未跳过的新版本时，增强终端等到普通输入框空闲时再显示提示框，不抢焦点；纯文本终端在下次读取输入前显示。输入 `/update` 会重新检查，可立即更新、稍后或跳过该构建。安装完成后重新运行 `miniagent`。网络不可达时照常启动，也可用 `--no-update-check` 跳过检查。源码和 pip 安装继续使用原安装方式更新。已有 0.3.1 便携版需先手动升级一次。

0.4.19 起，交互更新只接受更高版本。同版本不同摘要视为发布冲突。增强终端在下载、校验与安装期间实时展示带进度条、速度、剩余时间、来源和阶段信息的卡片下载框（支持按 `Esc` 或 `Ctrl+C` 随时取消，`--plain` 沿用标准错误进度行）。更新源使用 HTTP，请在可信网络中安装。SHA-256 能核对内容，无法单独认证服务身份。使用 `miniagent --version --verbose` 查看发行包对应的提交、摘要与默认更新源。

### 日常部署

已有分发源的 Linux 主服务器需要 Git、Make 和 Python 3.10+，部署不需要开发环境或测试依赖。确认本机 8765 端口的分发服务正在运行，并使用当前项目的 `dist/releases/`。

将功能合入 `main`。新版本在提交前同步 `miniagent/__init__.py`、`pyproject.toml` 和 [CHANGELOG](../CHANGELOG.md)。按[提交检查](development.md#提交检查)完成快速检查，需要完整回归时在开发环境运行 `python scripts/dev.py check-full`。提交并同步到服务器，工作树干净后，在项目根目录执行：

```bash
make deploy
```

命令读取源码版本，检查提交、构建输入、现有标签和归档，构建并切换分发清单和服务器启动器。`deploy` 和 `release` 都不运行测试套件，默认不额外试装、重复下载或执行客户端。服务器仍从正式源安装，要求清单与预期一致，下载时校验包大小与 SHA-256。它只读访问 Git，不拉取、提交、打标签或推送。包和历史记录保存在 Git 忽略的 `dist/releases/` 下。没有标签时历史记录中的 `git_tag` 为 `null`。不要用 `git clean -x` 清理分发主机的归档。

构建时从 `CHANGELOG.md` 对应版本提取第一条列表项，去掉链接地址、反引号和加粗标记，最多保留 80 个字符，作为 `manifest.json` 的可选 `summary`。首条请简述用户可见的变化。没有摘要时提示框仍显示版本和 `/update`。

同一提交可重复部署。版本已被其他提交占用时，先递增版本并提交上述文件。部署命令不会自动修改版本。更新服务路由时仍需重启服务。

### 正式发布与标签

需要 Git 标签时可直接执行以下流程，也可在日常部署后对同一提交执行。以 0.4.19 为例：

```bash
make release VERSION=0.4.19
miniagent --version --verbose
git push --atomic origin main refs/tags/v0.4.19
```

与日常部署相同，发布命令检查工作树、提交与版本，构建一次并保存压缩包与 `dist/releases/history/<版本>.json`，原子切换清单，从正在运行的 8765 服务安装并更新本机启动器。切换失败时恢复先前的清单和启动器，保留已归档包。成功后额外创建带摘要的本地标签。Git 推送是独立步骤，失败时核实远端后重试，禁止强推。

同一提交、版本和摘要可重复部署。已有记录或标签与新包不符时需递增版本。构建时间只写入历史记录。服务每次请求重新读取清单，切换版本无需重启。修改服务路由时再重启 `miniagent-distribute.service`。

### 可选核验

`make deploy VERIFY=1` 或 `make release VERSION=x.y.z VERIFY=1`（脚本参数 `--verify`）在切换前通过独立回环服务试装，切换时额外从 8765 回读清单和压缩包并核对摘要，运行安装后的启动器核对版本、提交和摘要。仍不跑单元测试。需要确认公网可达时，另从外部下载清单和压缩包并与服务器归档对照。

### 回滚

```bash
make rollback VERSION=0.4.17
```

回滚依赖已归档清单及摘要匹配的原包，不重新打包。它切换更新源与服务器启动器，保留用户配置、历史会话和旧安装目录。其他机器需重新运行安装器才能显式降级。恢复最新版本时，在对应 main 提交上再次运行 release。不要重写标签。

## 5. 离线构建或安装

若 `dist/wheels/` 已有完整缓存，可直接按通常方式使用 `--build`，无需指定 `--wheel-dir`。后者用于明确指定外部 wheel 目录，不会联网下载或写入默认缓存。

没有缓存且分发机器无外网时，预先提供下面三份 wheel：

- `prompt_toolkit-3.0.53-py3-none-any.whl`
- `wcwidth-0.9.1-py3-none-any.whl`
- `ruamel_yaml-0.19.1-py3-none-any.whl`

```bash
python3 scripts/distribute.py --build --wheel-dir /path/to/wheels --port 8766
```

使用端只需能访问分发服务；使用模型仍需能访问相应 API。完全通过文件传输安装时，可复制生成的 `miniagent-<版本>.tar.gz`，用系统 Python 解包官方生成的包后直接运行：

```bash
python3 -m tarfile -e miniagent-0.3.1.tar.gz "$HOME/apps"
python3 "$HOME/apps/miniagent-0.3.1/agent.py" -C /path/to/project
```

## 6. 作为后台服务

分发程序以前台方式运行，可交给现有进程管理器。Linux 使用 systemd 用户服务时，例如创建 `~/.config/systemd/user/miniagent-distribute.service`：

```ini
[Unit]
Description=MiniAgent distribution

[Service]
WorkingDirectory=%h/Mini-Agent-Harness
ExecStart=/usr/bin/python3 %h/Mini-Agent-Harness/scripts/distribute.py --bind 0.0.0.0 --port 8765
Restart=on-failure

[Install]
WantedBy=default.target
```

先构建发布包，再运行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now miniagent-distribute`。按实际源码位置修改路径；需要退出登录后仍运行时，由服务器管理员为该用户启用 linger。systemd 是可选托管方式，分发程序本身不依赖它。
