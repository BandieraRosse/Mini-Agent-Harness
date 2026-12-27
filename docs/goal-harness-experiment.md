# 目标与 Harness 实验

[文档索引](README.md) · [仓库首页](../README.md) · [Agent 开发入口](../AGENTS.md)

2026-12-27，分支 `experiment/goal-harness`。先看[目标模式](usage.md#目标模式)、[脚本事件](usage.md#json-lines-事件)和[逐题数据](../experiments/results/)。这份记录用来比较本机的开发版本。样本量、模型路由和任务选择均不支持对外部产品或完整榜单做性能推断。

## 结论和覆盖范围

本机原有 20 题清单，已缓存 7 个实例镜像。本次补齐 8 个，另外 5 个因下载未完成而未测。共评估 **15 道不同题目，147 次解题，154 份评分记录**。其中 Astra 119 次，Gemini 28 次。额外 7 份是同一会话复查前的快照。官方参考补丁另跑 15 题，14 题通过。

| Astra high 普通模式，15 题 | 通过 | 空补丁 | 请求 | 未缓存输入 | 平均秒数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 主线 `d596a8e` | 9 | 0 | 176 | 306095 | 203.7 |
| 探索版 `7b5ed4e` | 8 | 1 | 164 | 292380 | 209.3 |

每个提交在每题只取该组首跑结果。前 13 题逐题一致。最后加入的[两道 Seaborn 题](../experiments/results/seaborn.jsonl)中，两版都通过 3187。探索版在 3069 的第 5 次已计量回复之后遇到 `APIError-200`，没有生成补丁。同配置单独重跑通过，首跑记录和上表均保留原判。只看官方参考补丁通过的 14 题，主线为 9/14，探索版为 8/14。提前中断会减少请求和用量，需要与修复结果一起看。

**可以确认的收益**包括目标恢复、可检查的验收状态、独立副本的维护流程和合成历史下的本地请求准备提速。这批数据没有显示功能通过率提高。未运行 Codex 产品的同条件对照，不能推断两者能力相当。

## 设计依据

- [OpenAI 的 Goals 用法](https://developers.openai.com/cookbook/examples/codex/using_goals_in_codex)和[长任务执行经验](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents)都强调把目标、进展和验证方式写清楚。MiniAgent 将用户目标和预算放进会话，恢复需明确指令，并在收尾时区分完成、受阻与暂停。
- 参考[OpenAI 的 Harness 工程实践](https://openai.com/index/harness-engineering/)，把可以机械判断的要求交给执行层。指定验收命令时，模型需要获得正常授权，执行并观察成功退出。后续写入、其他命令、追问或恢复会使这一结果失效。实际业务是否满足仍取决于检查的内容。
- [SWE-bench Verified](https://www.swebench.com/verified) 用独立测试判定代码修复，[官方 FAQ](https://www.swebench.com/SWE-bench/faq/)说明评估方式。[OpenAI 对 Verified 的复查](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/)指出训练数据重叠和测试误判等问题。本实验因此单列官方参考补丁检查，也记录超时、空补丁与执行成本。

## 怎样读结果

[首批数据](../experiments/results/verified.jsonl)涵盖开始时的 7 题和定下第二版策略后导入的 3 题。没有向解题模型提供参考补丁、评分器测试或此前的解题记录。输入列为全组服务端累计 token，包含缓存，耗时为解题阶段均值，单位为秒。模型名按请求路由记，无法从中确定上游权重版本。

| 初始 7 题 | 通过 | 超时 / 空补丁 | 平均请求 | 平均工具调用 | 输入 | 未缓存输入 | 平均耗时 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Astra 原版 high | 4 | 0 / 0 | 9.14 | 22.29 | 657523 | 98318 | 127.0 |
| Astra 原版 max | 4 | 0 / 0 | 11.14 | 31.86 | 1318305 | 170590 | 213.5 |
| Astra + mini-SWE-agent | 4 | 0 / 0 | 10.00 | 10.86 | 694928 | 103854 | 296.9 |
| Astra 目标首版 | 4 | 0 / 0 | 10.29 | 24.29 | 747979 | 100467 | 282.9 |
| Astra 第二版 | 4 | 0 / 0 | 7.71 | 17.29 | 497617 | 100410 | 172.3 |
| Astra 暂停恢复 | 4 | 0 / 0 | 10.57 | 16.71 | 617194 | 132817 | 156.1 |
| Gemini 原版 | 3 | 3 / 3 | 34.57 | 50.14 | 11352979 | 873554 | 715.9 |
| Gemini 目标首版 | 3 | 4 / 4 | 29.71 | 44.57 | 9151263 | 812552 | 808.1 |
| Gemini 第二版 | 4 | 2 / 1 | 32.86 | 45.71 | 11673673 | 867933 | 706.7 |

原版为 `d596a8e`，目标首版为 `a7ebef8`，第二版为 `0265990` 普通模式，暂停恢复为 `c6dcf50` 目标模式。第二版同时改变了剩余轮数提示和故障复现指引，不能单独归因。Astra 使用 `gpt-6.3-astra`，除标出的 max 使用 high。Gemini 使用 `gemini-4-neon-xhigh`，推理参数 auto。

| 补充 3 题 | 通过 | 平均请求 | 输入 | 未缓存输入 | 平均耗时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Astra 原版 high | 2 | 12.33 | 568868 | 66131 | 226.0 |
| Astra 第二版 | 2 | 9.33 | 376981 | 68267 | 196.7 |
| Astra 暂停恢复 | 2 | 11.00 | 447522 | 84657 | 267.9 |

**Astra 这 10 题的通过集合相同。** 原版 high 和第二版都通过 6 题。总请求从 101 降到 82，总输入从 1226391 降到 874598，但未缓存输入从 164449 增至 168677。不同批次的网关负载和响应时间有较大差异，这些数据不能证明省钱或更快。Gemini 第二版比原版多通过 `django__django-13158`，仍有两个超时。

**恢复与修复分别计分。** 10 道 Astra 暂停恢复任务都在第 3 轮后关闭会话、客户端和进程管理器，从临时磁盘记录新建对象并在同一工作树继续。10 次均重新执行并通过 `git diff --check`，独立功能测试通过 6 次。这条命令只校验差异格式。此实验覆盖有序退出后恢复，未模拟断电、系统重启或更换主机。

**参考补丁也要检查。** 初始 7 题的官方参考补丁全通过。补充 3 题中 `sympy__sympy-13852` 的参考补丁运行测试时同样出现异常与断言失败。原始统计保留此题。只看参考补丁通过的实例，Astra 两版均为 6/9。另三道失败是两个 Django 实例和一个 Pylint 实例。验收时可看到组合查询排序、模型父链接的边界行为仍有问题，Pylint 的测试收集因缺少常量中断。没有因个别失败而替换题目。

## 重复实验和新增题目

[第二批逐题数据](../experiments/results/replication.jsonl)包含 43 次尝试。对首批 7 题再跑一次，Astra 原版 high 和第二版普通模式仍各通过 4 题，逐题结果相同。这次请求量分别为 62 和 64 次，输入为 585560 和 628273 token，未缓存输入为 93570 和 104325 token。第一轮的请求量优势没有稳定复现。

在第二批新增的 Pylint 8898、Sphinx 8551 和 Sphinx 9229 上，官方参考补丁全部通过。Astra 原版、启用重叠读取优化的普通模式、目标恢复模式、参考适配器都只通过 Sphinx 8551。另两题的官方判定各有一项应修复的测试失败。

| 新增 3 题，Astra high | 通过 | 总请求 | 平均工具调用 | 未缓存输入 | 平均秒数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 原版 `d596a8e` | 1 | 47 | 42.3 | 88329 | 292.1 |
| 普通模式 `e49df52` | 1 | 53 | 35.7 | 94428 | 366.2 |
| 目标恢复 `102b1a4` | 1 | 56 | 33.3 | 113990 | 350.7 |
| mini-SWE-agent | 1 | 51 | 20.7 | 105948 | 417.3 |

加上对补充 3 题的参考适配器复测，固定版本的原版 high 与 mini-SWE-agent 在 13 题上逐题相同，均通过 7 题。排除官方参考补丁也失败的实例后为 7/12。目标恢复的两版在各自题集上共 13 次重载并通过指定的格式检查，功能通过 7 次。此处合计用于说明恢复覆盖面，不把不同提交当作同一版计分。

另测 `gemini-4-neon-medium`，7 题中 5 次遇到 HTTP 429，2 次超时，5 次没有补丁。保留了中断前的工作树成果，其中一份补丁通过。此组反映路由限制，不足以比较模型能力。

## 固定版本对照

[第三批逐题数据](../experiments/results/current.jsonl)固定运行端为 `7b5ed4e`。普通模式一次跑完 13 题，与 `d596a8e` 的三个不重复批次逐题配对。二者都使用 Astra high、默认 256k 窗口，均没有超时、空补丁或评分错误。

| 13 题普通模式 | 通过 | 请求 | 工具调用 | 输入 token | 未缓存输入 | 平均秒数 | 中位秒数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `d596a8e` | 7 | 148 | 364 | 2326713 | 252778 | 187.9 | 169.7 |
| `7b5ed4e` | 7 | 138 | 345 | 2029129 | 246947 | 205.8 | 157.9 |

逐题没有胜负变化。总输入下降约 12.8%，未缓存输入下降约 2.3%。平均耗时上升，中位耗时下降。只有一次完整配对，网关负载、缓存和生成选择都可能造成变动。

这 13 题中，探索版未通过的 6 题均未满足全部目标测试。Django 10554 和 12325 各有 2 项目标测试失败，已有回归测试分别通过 23 项和 201 项。Pylint 4604 的评分报告列出 21 项目标失败，回归通过数为 0，结合测试收集中断来看，不能解读为 21 个独立的代码缺陷。其余三题各有 1 项目标失败。较早的记录没有首次编辑或测试命令的轮次，`null` 不能当作从未测试。

### 小窗口恢复压力测试

首批 7 题启用目标和第 3 轮重载，显式窗口为 32768。两次运行都在同一题集上验收。压缩、回退和请求列均为全组总数。

| 版本 | 通过 | 重新加载 | 通过命令 | 压缩 / 回退 | 请求 | 未缓存输入 | 平均秒数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `102b1a4` | 4 | 7 | 6 | 23 / 10 | 114 | 332799 | 245.6 |
| `7b5ed4e` | 4 | 7 | 7 | 16 / 2 | 116 | 294657 | 267.6 |

第一次有 21 次压缩集中在 Django 10554，该题触及 900 秒时限。针对大批工具结果可能直接撑破压缩请求的情况，后续版本先尝试有界预览，并在小窗口压缩后给新结果留空间。复测无超时，功能通过集合不变。只有 3 题和 2 题分别发生压缩，不能从中估计典型回退率。

### 同会话复查

[复查前后的评分记录](../experiments/results/review.jsonl)来自同一组 7 次解题。运行端固定为 `7b5ed4e`，Astra high，默认窗口。首次正常结束时保存一份补丁，继续在同一会话中要求模型对照题面检查差异、尝试用测试推翻自己的假设、只改有证据的问题。初稿和最终稿各自进入独立评分容器。

| 阶段 | 通过 | 累计请求 | 输入 token | 未缓存输入 | 平均秒数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 首次结束 | 4/7 | 60 | 584528 | 103976 | 150.7 |
| 追加复查后 | 4/7 | 96 | 1165457 | 136951 | 264.0 |

7 次都进入复查。Django 12325、Pylint 4604、Pytest 7571 的补丁发生了变化，7 题的判定均未改变。Django 13158 复查时记录 `APIError-200`，按保留的工作树评分，未改动的初稿仍通过。该错误标签只说明接收或解析阶段出现异常，不能推断具体原因。鉴于额外成本和当前样本的结果，复查仅保留在实验运行器中，不作为日常默认步骤。

## 在独立副本中维护 MiniAgent

在两个临时 Git 仓库中分别运行一次普通模式和目标恢复模式。运行端使用 `8ec6eec`，模型为 Astra high。待修复副本取自修复前的 `102b1a4`，只提供 `miniagent/`、入口、项目元数据、使用与架构文档，以及 `test_goals`、`test_core`、`test_compaction` 和测试辅助文件。模型无权访问运行端源码或实际开发仓库。命令在断网、无额外能力的非 root Linux 容器内运行，Python 3.11.5。上下文窗口 48000，工作轮次上限 50，总时限 1500 秒。

任务要求从 main 创建独立分支，排查目标在自动压缩耗尽预算后仍请求模型的情况，修复同类路径，补测试和文档，执行三组测试与差异检查，提交到该分支并报告结果。没有告知函数名或具体修复方案。原副本的 115 项测试通过。在另一干净容器中，以 `8ec6eec` 的目标测试替换原目标测试后，117 项中新增的两项都会失败。评分时只应用候选补丁中的 `miniagent/` 变动，再运行这 117 项。

| 模式 | 请求 | 压缩 / 本地回退 | 输入 / 未缓存输入 | 秒数 | 含模型新增的测试 | 独立验收 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 普通 | 34 | 3 / 0 | 544961 / 113784 | 616.0 | 118/118 | 117/117 |
| 第 3 轮后恢复目标 | 36 | 4 / 1 | 617486 / 153299 | 603.4 | 118/118 | 117/117 |

两次均在独立分支提交一次，工作树干净，初始 main 未增加提交。目标组重载后也通过了指定命令。两个候选补丁仅用于评估。这项任务验证了约十分钟的独立维护流程，无法推断多小时无人值守的成功率。

## 复算与复跑

仓库中的[报告程序](../experiments/verified_report.py)只依赖 Python 标准库。每行数据含一组实验的参数与逐题判定，包含空补丁。对照要求题号、模型、推理档、API、基础任务模板摘要、轮数、时间和输出限制相同。官方评分器错误会阻止成对比较。参考补丁过滤只影响复算，原始数据保持完整。

```bash
python experiments/verified_report.py experiments/results/verified.jsonl --pair astra-baseline astra-budget-v2
python experiments/verified_report.py experiments/results/verified.jsonl --pair holdout-main holdout-budget-v2 --passing-controls-only
python experiments/verified_report.py experiments/results/verified.jsonl experiments/results/replication.jsonl --pair astra-baseline,holdout-main,extra-main miniswe-astra,holdout-reference,extra-reference
python experiments/verified_report.py experiments/results/verified.jsonl experiments/results/replication.jsonl experiments/results/current.jsonl --pair astra-baseline,holdout-main,extra-main astra-current
python experiments/verified_report.py experiments/results/replication.jsonl experiments/results/current.jsonl --pair astra-window32 astra-window32-fit
python experiments/verified_report.py experiments/results/review.jsonl --pair initial astra-review
python experiments/verified_report.py experiments/results/verified.jsonl experiments/results/replication.jsonl experiments/results/current.jsonl experiments/results/seaborn.jsonl --pair astra-baseline,holdout-main,extra-main,sea1-main,sea2-main astra-current,sea1-current,sea2-current
```

同一侧用逗号拼接批次时，提交、执行器、模式和预算等参数必须完全相同且题号不得重复。逐题 `tests` 只保留官方 `FAIL_TO_PASS` 和 `PASS_TO_PASS` 两类测试的成功与失败数量。前者检查要修复的行为，后者检查应保持的行为。报告中缺少明细时省略 `tests`，不能视为测试通过。收集错误也可能导致测试未被执行，因此零回归失败仍需结合执行数量判断。

真实解题用[实验运行器](../experiments/verified.py)。需要另备已有的 WSL 评测目录、`run_benchmark.py`、`docker_sandbox.py`、`tasks_20.json`、本地 Verified 数据集、官方实例镜像和可用的模型配置。本机用 Ubuntu、Python 3.12.13、SWE-bench 5.0.2。安装 MiniAgent 无需这些依赖。下例中 `REPO` 与 `SUITE` 是绝对路径，`CONFIG` 指向评测套件已有配置。只用可信 Git 存档和可信评测脚本。

```bash
git -C "$REPO" archive --format=zip --output=/tmp/miniagent-snapshot.zip c6dcf50 miniagent
cd "$SUITE"
python "$REPO/experiments/verified.py" ../runs/goal-3 --source /tmp/miniagent-snapshot.zip --config "$CONFIG" \
  --goal --resume-after 3 --workers 2 --grade --ids pytest-dev__pytest-6197 sympy__sympy-13852 sympy__sympy-20801
python "$REPO/experiments/verified.py" ../runs/goal-3 --grade
python "$REPO/experiments/verified_report.py" ../runs/goal-3 --export ../runs/counters.jsonl
```

- 每组使用新目录。保持相同清单重跑可以补齐缺失记录。只传目录和 `--grade` 可重新调用评分器。省略 `--ids` 会选取清单内当前已缓存的全部镜像，精确复现时请按数据中的 `cases` 指定。
- 固定 Responses，默认每题最多 50 个工作轮次、900 秒、每请求最多 16384 输出 token。计时从尝试解题开始，已在进行的网络或进程清理可能稍后结束。分段实验共享总时限并把轮数分成 3 和 47。请求数按得到响应的调用统计，时间中断的未完成请求可能没有用量。
- 可用 `--context-tokens 32768` 单独测试小窗口。运行器在会话恢复前后累计完成的上下文压缩次数 `compactions`，其中采用本地回退的次数记为 `fallbacks`。单次压缩可能包含多次模型请求。旧数据缺失计数时不视为零，报告拒绝将显式窗口不同的两组直接配对。该参数不适用于参考适配器。
- 实验参数 `--review` 仅用于普通模式。首次正常结束且预算尚有余量时，用容器内的临时 Git 索引抓取当前补丁，在同一会话追加一次通用复查请求。复查须读差异、尝试反证和验证必要修改，沿用剩余轮数和同一计时器。模型看不到评分结果。与 `--grade` 合用会依次评测 `initial/` 中的首次补丁和运行目录中的最终补丁。若没有进入复查，两侧保留同一结果并标记 `reviewed=false`。对照时区分是否复查、补丁是否变化以及功能是否通过。
- 文件工具限制在挂载的测试仓库。命令经套件的离线容器执行，采用信任模式，禁用联网搜索、图片和会话协作。仅在一次性目录内对比起始提交收集新文件、暂存内容与已提交变动。日常 MiniAgent Shell 没有这层容器隔离。
- `--reference` 使用本地 mini-SWE-agent 3.1.0 适配器，沿用相同的基础题面并添加其提交标记，只有 Bash 工具。数据中该行的提交号对应加载配置的 MiniAgent 存档。其工具、重试及计时实现不同，缺失的错误与截断计数不能解读为零次失败。
- 参考补丁单独使用官方评分器的 `--predictions_path gold --run_id control --instance_ids ...` 运行。导出时按题集追加 `--gold 参考结果目录`。补丁、原始会话和评分日志不随仓库分发。

## 本地请求准备耗时

对主线和最终运行代码另做串行复测，Ubuntu、Python 3.12.13，取 `--repeats 31` 的进程 CPU 时间中位数。每项含 100 次历史读取。下表的字节数为假客户端收到的消息与工具定义的序列化大小。

| 步长与协议 | 主线 `d596a8e` 毫秒 | 探索版 `05b91c9` 毫秒 | 主线字节 | 探索版字节 |
| --- | ---: | ---: | ---: | ---: |
| 64 行，Chat | 33.543 | 20.308 | 433310 | 433460 |
| 64 行，Responses | 31.252 | 20.025 | 433310 | 433460 |
| 16 行，Chat | 29.704 | 17.732 | 430038 | 291980 |
| 16 行，Responses | 29.740 | 17.327 | 430038 | 291980 |

不同提交的运行指令也有调整，非重叠样本的请求增大了 150 字节。Responses 的本地时间下降约 36%，不含远端模型生成和网络等待。以下分阶段数据用来区分请求复用和重叠读取各自的影响。

用[合成历史基准](../experiments/context_cost.py)生成 10 或 100 次文件读取，每次 64 行混合中英文，运行一次完整的本地任务回合。使用假客户端，不含模型网络等待。每项预热一次，取 15 次进程 CPU 时间中位数，单位为毫秒。

| 协议与历史 | `0265990` | `3310897` |
| --- | ---: | ---: |
| Chat 10 次读取 | 5.137 | 2.879 |
| Chat 100 次读取 | 36.944 | 21.729 |
| Responses 10 次读取 | 4.604 | 2.689 |
| Responses 100 次读取 | 45.770 | 21.853 |

同一负载下传给客户端的消息与工具定义摘要一致。优化只在本轮压缩检查未触发时复用结果。后续 `202c2d3` 保留了旧实验脚本重载 `compact()` 的入口。复测可用 `python experiments/context_cost.py --source /tmp/miniagent-snapshot.zip`，省略存档则测当前工作树。

另用 `--stride 16` 模拟同一文件相邻 64 行窗口间重叠 48 行的情况。与 `4983984` 对照，启用[重叠行复用](architecture.md)后，100 次读取的消息和工具定义序列化长度从 430188 字节降到 291980 字节（约 32%）。这里比较的是假客户端收到的数据，不能直接换算为网络字节、计费 token 或真实仓库的平均降幅。回归测试按行从引用重建原始页，另测有修改、预览截断、列分片和不连续行号。
