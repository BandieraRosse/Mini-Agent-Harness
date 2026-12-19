# Gemini 接入 CLIProxyAPI 运维记录

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

2026 年 11 月 27 日，本服务器使用 CLIProxyAPI `8.0.13` 将 `gemini-4-neon-xhigh` 接入现有的 OpenAI 兼容中转。Usage Keeper 确认请求由 `antigravity` 处理并返回 HTTP 200。现有 GPT 路由使用 `codex`，也通过了同出口测试。

## 现有配置

| 项目 | 配置 |
| --- | --- |
| 网关 API 地址 | `https://124.221.221.10:8443/v1` |
| 推理接口 | `POST /v1/chat/completions` |
| Gemini 模型 | `gemini-4-neon-xhigh` |
| GPT 验证模型 | `gpt-6.2-sol` |
| 网关出站 | Mihomo `http://127.0.0.1:7890`，规则 `MATCH,GPTPOOL` |
| Gemini 上游授权 | Antigravity OAuth，由 CLIProxyAPI 保存在 `auths/` |
| 客户端认证 | CLIProxyAPI 客户端 API key，服务器本机脚本从 `client.key` 读取 |

Google AI Pro 的 Antigravity 额度与 Gemini Developer API 的项目计费独立。Google 官方 FAQ 对个人 Antigravity 登录经第三方工具转发有明确限制，以下记录反映本服务器的实际测试结果。[Google Antigravity FAQ](https://antigravity.google/docs/faq)

## 接入步骤

1. 在浏览器所在的电脑用 SSH 转发 OAuth 回调端口，再在服务器启动登录。

   ```bash
   ssh -L 51121:127.0.0.1:51121 ubuntu@124.221.221.10
   cd /home/ubuntu/cliproxyapi
   ./bin/CLIProxyAPI --config config.yaml --antigravity-login --no-browser
   ```

   用开通 Google AI Pro 的账号打开终端输出的授权链接。若浏览器无法连接 `localhost:51121`，等终端出现粘贴提示，将完整回调 URL 粘贴回该终端。终端显示凭据已保存后，再验证推理。[CLIProxyAPI Antigravity 登录文档](https://help.router-for.me/configuration/provider/antigravity)

2. 在服务器上发一条 Gemini 请求，再在 Usage Keeper 核对模型、提供商和状态。

   ```bash
   cd /home/ubuntu/cliproxyapi
   bash client/gemini.sh '只回复 OK'
   ```

   预期输出 `OK`。Keeper 对应记录应显示 `gemini-4-neon-xhigh`、`antigravity` 和 HTTP 200。网关证书签给 `124.221.221.10`。本机脚本用该地址校验证书，并把连接指向 `127.0.0.1:8443`。

3. 用 [MiniAgent 接入说明](usage.md#google-ai-pro-模型) 配置终端客户端。MiniAgent 使用 `--provider openai` 和同一个网关 API 地址，模型填 `gemini-4-neon-xhigh`。本次验收确认了网关 API 调用，MiniAgent 的端到端推理未纳入成功记录。

## 故障与处理

| 现象 | 本次处理 |
| --- | --- |
| Google `403 VALIDATION_REQUIRED` | 使用同一 Google 账号打开响应中的 `validation_url`，在浏览器完成验证。回调链接和验证链接只在本机使用。 |
| 网关 `503 auth_unavailable` 引用旧 403 | Keeper 显示凭据因先前的 403 处在冷却期。到达记录中的下次重试时间后，重新发一次请求才能看到最新上游状态。 |
| Google `400 User location is not supported` | 账号地区更正为新加坡后，个人电脑的官方 AGY 已能使用，服务器仍收到地区 400。切到 `日本JP-HY2` 后，服务器的 Gemini 请求首次返回 HTTP 200。 |
| `verify.py` 返回 TLS 校验错误 | 本次用 `client/gemini.sh` 验证。该脚本使用证书对应的网关地址和系统信任链。 |

## 双模型验证与故障切换

逐个切换节点后，分别通过同一网关请求 `gpt-6.2-sol` 和 `gemini-4-neon-xhigh`。以下 7 个节点双通过，顺序与已落盘的 Mihomo `GPTPOOL` 故障切换优先级一致。

1. `日本JP-HY2`
2. `新加坡-优化-GPT`
3. `新加坡-优化2-GPT`
4. `台湾-优化2-GPT`
5. `美国LA-优化-GPT`
6. `美国LA-优化2-GPT`
7. `美国LA-优化3-GPT`

`英国-优化-GPT` 的 GPT 请求通过，Gemini 返回 HTTP 400，因此未加入自动组。`GPTPOOL` 使用 Mihomo 的 `fallback` 模式，每 60 秒检查是否能访问 `https://www.gstatic.com/generate_204` 并得到 HTTP 204。探测反映节点连通性。节点仍能连通而模型返回地区 `400` 时，Mihomo 不会因该推理错误切换。[Mihomo 故障切换文档](https://wiki.metacubex.one/en/config/proxy-groups/fallback/)

- 服务器上的双模型测试脚本 `test-gpt-gemini-nodes.sh` 用于手动逐节点验证，会改变共享出口。在自动组上用它固定节点后，需要重新清除固定选择，才能恢复自动故障切换。
- 服务器上的故障切换部署脚本 `configure-mihomo-failover.sh` 支持 `--check` 校验和 `--apply` 部署。部署会备份现有 Mihomo 配置、热加载、清除固定选择并核对节点列表。运行检查失败时会尝试恢复原配置。

本次在 Usage Keeper 查到 `20:45:45` 的 Gemini HTTP 200。随后在 `20:53:21` 和 `20:53:23` 分别记录 GPT 和 Gemini 的 HTTP 200，时间均为北京时间。故障切换配置已落盘，未做主动断开主节点的演练。

## 2026-12-19 升级与 Claude 工具调用排错记录

### Claude 偶发 `UNKNOWN_TOOL` 根因

- **现象**：MiniAgent 使用 `claude-opus-5-5` 经本机 CLIProxyAPI 发起调用时，偶发调用不存在的工具名（例如 `sport_run_command`），MiniAgent 返回 `UNKNOWN_TOOL`，模型在下一轮自动改回正确名称并恢复执行。
- **根因**：CLIProxyAPI 仅对 Claude OAuth 通道启用工具别名伪装（`mcp__<server>__<word>_<tool>`，例如 `mcp__mouse_velvet__sport_run_command`）。当模型偶发漏写 `mcp__<server>__` 前缀、只输出 `<word>_<tool>` 时，代理回程反向映射未命中，会原样透传给 MiniAgent。GPT / Gemini 通道不做该改写，不受影响。
- **结论与跟踪**：非 MiniAgent 缺陷，不在 MiniAgent 侧做模糊后缀匹配。上游 `router-for-me/CLIProxyAPI` 社区已提交 PR #8574（新增 `upstream.claude.disable-mcp-tool-alias` 配置项），当前尚未合并；对 Claude OAuth 凭证不建议直接开启 `disable-claude-cloak-mode: true`。

### CLIProxyAPI 升级至 `8.1.31`

- **变更**：2026-12-19（北京时间）将本机 `/home/ubuntu/cliproxyapi/bin/CLIProxyAPI` 从 `8.0.13`（commit `d7914afd`）升级至 `8.1.31`（commit `4bcc50d0f`，BuiltAt `2026-12-17T17:59:04Z`），以同步 Claude Code 指纹基线（`2.1.351`）与多轮工具别名/缓存修复。
- **操作**：先备份原二进制至 `/home/ubuntu/cliproxyapi/bin/CLIProxyAPI.v8.0.13.bak`，将 `install.sh` 中 `version=8.0.13` 更新为 `8.1.31`，执行安装并通过官方 `checksums.txt` 的 SHA-256 校验，随后执行 `systemctl --user restart cliproxyapi.service`。`config.yaml` 与现有 `auths/` 凭据未修改。
- **验证**：
  - `systemctl --user status cliproxyapi.service` 显示 `active (running)`，线上 `/v1/chat/completions`、`/v1/responses` 与管理接口返回 HTTP 200。
  - `GET https://124.221.221.10:8443/v1/models` 返回 HTTP 200，共列出 86 个模型。
  - 通过 `/v1/responses` 使用 `claude-haiku-4-5-20251001` 完成 `add_numbers(19, 23)` 流式工具调用与结果回传，工具名正常还原为 `add_numbers`，最终回复包含 `42`。
  - 本机直接执行 `verify.py` 仍会因默认 `127.0.0.1` + 旧自签 `tls/ca.crt` 触发证书校验失败，属既有现象（见上表）。
- **回滚**：复制 `bin/CLIProxyAPI.v8.0.13.bak` 覆盖 `bin/CLIProxyAPI` 后重启 `cliproxyapi.service`。

### Claude 直连订阅失效记录（2026-12-19）

- **状态与处理**：本机原 `auths/claude-*.json` 对应的 Anthropic 直连 Claude 订阅已失效。已将该凭据移至 `/home/ubuntu/cliproxyapi/auths-disabled/`（权限 `0700`）并重启 `cliproxyapi.service`。
- **验证**：重启后 `GET https://124.221.221.10:8443/v1/models` 返回 66 个模型（`antigravity` 45 个、`openai` 21 个），原先 20 个已失效的 `owned_by=anthropic` 直连型号已从目录移除。
- **保留通道**：Google AI Pro 的 Antigravity OAuth 通道（`auths/antigravity-*.json`）不受影响，仍通过 `owned_by=antigravity` 暴露 `claude-opus-5-5-{high,medium,low}` 与 `claude-sonnet-5-5-{high,medium,low}`（以及全部 Gemini 型号）。
