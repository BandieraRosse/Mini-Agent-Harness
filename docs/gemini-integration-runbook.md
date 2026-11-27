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
