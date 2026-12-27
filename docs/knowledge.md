# 本地知识库、Agent 和 Skill

[文档索引](README.md) · [工具参考](tools.md) · [使用指南](usage.md)

## 第一次使用

> **默认禁用（可选功能）**：语料库与向量检索已隔离在 `miniagent/rag/` 中，默认关闭，不向模型暴露语料工具也不扫描语料库。如需使用，启动时传入 `--enable-rag`（或设置环境变量 `MINIAGENT_ENABLE_RAG=1`）。关闭时不提供语料库、向量服务的补全和帮助，也不显示 `/skills link` 及预设的语料库字段。已有数据保留，其他 `/skills` 与 `/agent` 操作仍可用。

启用后，在交互终端操作，或在本地 Web 侧栏打开“工作区管理”。终端可以直接输入以下命令。带空格的参数用双引号括起来。每个管理命令都支持 `help`。

```text
/corpus create 项目
/corpus add 项目 docs
/corpus docs 项目
/corpus search 项目 "压缩 上下文" keyword
/corpus status 项目
```

接着向模型提问，例如“请用 search_corpus 搜索项目库，必要时用 read_document 读原文，说明中断恢复时怎样避免重放命令。请列出依据的文件和行号。”终端展开工具记录可以查看检索片段。Web 面板点击库名可查看分块数量、索引数和文档，再点击文档分页预览。

### 文档与索引

| 操作 | 命令 |
|---|---|
| 查看库及文档数、字符数 | `/corpus list` |
| 重命名、删除 | `/corpus rename 项目 工程`、`/corpus delete 工程` |
| 导入单文件或目录 | `/corpus add 项目 README.md` |
| 分页浏览 | `/corpus docs 项目 0` 每页 50 份，`/corpus read 项目 1 0` 每页 4 块。末项是从零开始的偏移 |
| 按当前文档 ID 更新、移除 | `/corpus update 项目 1`、`/corpus remove 项目 1` |
| 重建、选择、删除向量索引 | `/corpus index 项目 local`、`/corpus use 项目 local`、`/corpus unindex 项目 local` |

导入保存本地快照。重复导入同一路径会比较 SHA-256，内容改变后替换文档并分配新 ID，旧片段和向量随之删除。修改源文件后需要重新导入或更新。移除快照不影响原文件，也不清除已经进入会话的片段。删除库之前先解除 Agent 和 Skill 的关联。

支持 UTF-8 文本和代码（含 Markdown、CSV、JSON、HTML）、DOCX 正文及表格段落。CSV 和 JSON 按原始文本索引。PDF 可在运行 MiniAgent 的解释器中安装 `python -m pip install pypdf`，源码安装也可用 `python -m pip install -e ".[pdf]"`。只提取文字层，不做 OCR。对于 PDF，行号指页内的提取文本，DOCX 和 HTML 使用解析后的行号。快照保存文件名、指纹、页码、节标题和行区间。

单文件上限 16 MiB，最多 400 万个提取字符、2000 页、1 万块。目录导入复用文件发现规则，单次扫描最多 1000 个候选文件，过大时请按子目录导入。检查返回的 skipped 列表了解解析失败原因。请仅导入有权读取和发送的资料，尤其留意仓库中的私有配置和日志。

### 向量服务

通过 `/corpus embedding help` 查看操作，例如 `/corpus embedding list`。下列旧写法 `/embedding` 仍可用，审批与密钥输入规则相同。

本地全文检索针对连续汉字用双字匹配，单字查询仍可用。FTS5 先按 BM25 选出候选，再优先展示匹配的章节开头和完整短语。例如搜索“上下文压缩”时，可以把“压缩”章节的开头排在只顺带提到该词的记录之前。

默认只使用本地关键词。建索引前，先启动已有的 Ollama 服务并准备好模型，或配置兼容 OpenAI 的向量接口。示例中的模型 ID 应按实际服务替换。

```text
/embedding set local http://127.0.0.1:11434/api/embed bge-m3
/embedding set remote https://example.org/v1/embeddings my-model
/embedding key remote
/embedding list
/corpus index 项目 local
/corpus search 项目 "任务被打断后怎样继续" hybrid
```

- `/embedding key 别名` 仅在交互终端隐藏输入。密钥按完整 URL 单独保存在用户配置目录的 keys 下，不能填在 URL、提示词或命令参数里。地址只接受 HTTPS 和回环 HTTP，拒绝重定向。不会沿用聊天密钥。
- 一个库可以保留多个模型的索引，建成时选中该模型。切换聊天模型不影响向量库。更换同一别名的地址、模型或执行 `/embedding delete 别名` 会清掉该别名的索引，保留原文和端点密钥。重建中断或失败时回滚本次修改。
- `keyword` 使用本地中英文分词、FTS5 和 BM25，缺少 FTS5 的新库使用词项匹配。中文索引使用单字和相邻双字。`vector` 用归一化向量点积进行精确扫描，适合小型语料库。`hybrid` 使用倒数排名融合合并两路结果。`auto` 在索引完整、联网开启且非只读时使用混合检索，其余情况走关键词。显式选择向量模式时，缺少索引会报错。
- **发送范围** 建索引会将导入的片段分批发送给所选向量服务，向量检索会发送查询词。即使是本机服务，也受联网开关和审批模式约束。ask 逐次审批，trust 自动允许。只读模式可做本地关键词检索。导入与关键词检索不调用模型，但模型调用工具后，返回的资料片段会随下一次聊天请求发送给聊天服务。
- SQLite 数据位于当前工作区独立存储目录的 `knowledge.sqlite3`，采用明文快照。即使 `--no-save` 关闭会话保存，显式管理的知识库、Skill 与 Agent 配置仍然保留。不要把其他来源的数据库直接放进此目录。

### 导出文档

```text
/corpus export 项目 "上下文压缩" excerpts.md keyword
/corpus publish report.docx
/corpus publish report.tex
```

`export` 直接整理命中片段及来源，`publish` 导出最近一个已完成回合的回答和该回合实际检索过的来源。后者要求该回合调用过语料检索或阅读工具并有匹配结果。检索来源用于复核，不说明每个片段都被模型引用。两条命令都支持 .md、.docx、.tex，仅新建文件。DOCX 按段落输出，TeX 使用 ctexart，正文按纯文本转义。

## Agent 配置

`/agent` 管理的是工作区配置预设，不会启动子 Agent。它可直接输入，不参与补全，Web 中称为“配置预设”。旧会话仍按原有预设限制工具、技能和可访问的语料库。

```text
/agent create review 代码审查 "优先核对资料与源码，请标注依据" - read_file,search_text,list_corpora,search_corpus,read_document [] 项目
/agent copy review second
/agent list
/agent use review
/agent off
/agent edit second 只读问答 "只基于项目文档回答" - list_corpora,search_corpus [] 项目
/agent delete second
```

创建和编辑依次指定名称、描述、提示词、可选模型 ID、工具、Skill、语料库。编辑整体替换（未启用 RAG 时保留既有语料库范围），列表用英文逗号分隔，中间跳过字段写 `-`，空列表用 `[]`。Skill 填完整名称，例如 `workspace:review-guide`。省略列表沿用现有可用范围。用 `/model` 选择服务、地址和模型，用 `/settings` 配置密钥。Agent 使用当前服务的凭据，切换配置保留会话，退出配置保留当前模型。先结束或取消待继续的任务再切换，编辑当前配置前先退出。

`/agent use` 切换模型时，按当前来源和目标模型读取已保存的思考档位，未设置时使用 `auto`。模型不变时保留当前档位，包括启动时指定的临时值。

工具白名单和 Skill、库的范围控制模型本次可见的工具和资料。原有文件、Shell 和联网审批仍然生效。已有会话中出现的内容不会被撤回，Shell 仍具备用户的系统权限。不同信任范围建议使用不同目录和新会话。

## 工作区 Skill

```text
/skills create guide 文档写作 "阅读关联语料，逐条给出来源"
/skills link guide 项目
/skills add guide templates/example.md README.md
/skills show guide
/skills edit guide 文档写作 "先查资料，再参考 templates/example.md"
/skills disable guide
/skills enable guide
/skills link guide -
/skills remove guide templates/example.md
/skills delete guide
```

`/skills` 刷新并列出当前可用项，`/skills list` 也列出停用项。管理操作只修改工作区目录。编辑重写 SKILL.md 的名称、描述和正文，保留资源。删除时将目录重命名为隐藏的 .removed- 前缀备份。关联库在 `read_skill` 结果中提供给模型，受 Agent 语料范围限制。

资源路径允许 assets/、references/ 和 templates/。例如先用 `/skills add guide assets/demo.png demo.png`，再用 `/skills attach guide assets/demo.png` 将图片排入下一个任务，沿用模型媒体支持、大小限制与附件留存规则。仅加载 Skill 不会自动发送媒体。脚本仍经原有命令执行流程。
