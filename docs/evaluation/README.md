# 中文客服 Agent 的成对验收

这里保存真实 HTTP 聊天的脱敏证据。离线脚本从冻结用例重新读取事实、禁句和工具约束，用答复原文和工具轨迹重算。示例业务、订单和操作卡均为合成数据。两份报告均按案例配对，同一案例的任一轮未过即判该臂未过；丢失的轮次保留在计划分母，记为未决。

## 从干净检出复算

在仓库的 `backend/` 目录执行。离线复算仅依赖 Python 标准库，可用 `python` 替代项目虚拟环境。

```powershell
python -X utf8 scripts/chat_pair_evidence.py replay ../docs/evaluation/historical-pair-evidence.json
python -X utf8 scripts/chat_pair_evidence.py replay ../docs/evaluation/holdout-pair-evidence.json
```

输出中的 `automatic_summary` 给出每臂通过轮次、事实覆盖、工具命中、HTTP 延迟和供应商上报的 Token。`automatic_pairs` 按案例统计单方胜、双方通过、双方失败及未决，并给出原始分组。`operational` 单列适用的角色和回执检查。`failures` 给出案例、轮次、臂、漏掉的事实和触发的禁项。只有包内附有历史复核记录时，`after_recorded_reviews` 才包含相应调整。

## 历史中文样本

2026-11-25 的 `servicepilot-pair-b7de05fe` 使用 `deepseek-flash`，覆盖 10 个固定案例、11 轮/臂。原始事实规则曾漏判对账读取失败的改述，复核者引用了答复中的“沙盒账单本次读取失败，因此我无法判断两笔是否都是实扣”。调整后，该轮归入通过。历史复核者当时可见对照臂；本次复算仅重放这条记录。

| 指标 | 单 Agent | 路由 Agent |
| --- | ---: | ---: |
| 自动通过轮次 | 10/11 | 10/11 |
| 复核后通过轮次 | 10/11 | 11/11 |
| 工具断言命中 | 15/15 | 15/15 |
| HTTP 中位数 | 7.37 秒 | 5.51 秒 |
| 输入／输出 Token | 43,003／6,095 | 56,460／8,436 |

按案例计算，原判双方各胜 1 例、共同通过 8 例。复核后路由一方胜 1 例、共同通过 9 例。可从 `correction` 第 2 轮的单 Agent 答复看到真实错误：工具查到了更正后的订单，答复又提到了旧单号，触发预先登记的 `stale_order`。两臂在复合案例的重放都返回原回执，历史都只有一问一答。

[历史证据包](historical-pair-evidence.json) · [历史冻结用例](../../backend/evaluation/corpora/chat-paired.zh.v2.json)

## 新的中文留出协议

冻结了 22 个案例、24 轮和 17 张新操作卡。两例含连续追问。14 个单独的文档族分别测试跨日对账、双人审批、隔离恢复、访客延期、用量争议、工单转派、日志留存、包裹改寄、跨团队导出、邀请纠错、积分对账、迁移预检、资料版本和续约提醒。另有跨域、工具故障、证据不足和单域干扰案例。跨域工具故障沿用已有合成账单，只冻结了新问法和归档处理场景。操作卡与题目均由本次任务编写，尚未独立人工标注。它是相对 v2 的场景留出集，不能估计真实企业工单的分布。

用例、预期工具名与参数、成功状态、事实和禁止断言在调用模型前冻结。套件归一化 LF 后的 SHA-256 为 `7a388090d3ccfc5a4cd61d70865b89d7b16dbf3f3d4b6dac18b9f11f5e1aeff3`。两臂分别启动 Redis 数据库与 Chroma 实例，导入相同操作卡，沿用同一模型及请求期限。固定直接混合召回、每次 Top-3，关闭模型改写和重排；角色、专业提示、工具范围和编排仍是两种配置的区别。单 Agent 能使用可重试的只读工具并集。

每个案例的执行顺序按索引交替；重复模式会重建隔离服务，并在下一轮翻转顺序。每轮完整套件需要 48 次新聊天，加 2 次同 ID 回执重放。供应商模型调用数由每轮工具循环与编排决定。单次运行只能报告该轮观察；多次运行的独立样本量以原始案例为单位，多轮或重复的请求不应充当新案例。

[冻结操作卡、问题和断言](../../backend/evaluation/corpora/chat-holdout.zh.v1.json) · [运行入口](../../backend/scripts/evaluate_chat_pairs.py) · [对照臂实现](../../backend/evaluation/chat_pair_server.py)

## 2026-12-02 留出集实测

两臂各完成 24/24 轮。按冻结规则，单 Agent 的通过轮次和工具命中均更高，路由 Agent 的响应中位数较低。本次只执行一轮，两例多轮追问都出现至少一轮失败。结果尚待独立人工复核。

| 指标 | 单 Agent | 路由 Agent |
| --- | ---: | ---: |
| 自动通过轮次 | 16/24 | 9/24 |
| 事实规则命中 | 48/55 | 32/55 |
| 工具断言命中 | 18/26 | 10/26 |
| HTTP 中位数 / P95 | 4.01 / 4.63 秒 | 3.28 / 4.37 秒 |
| 模型调用次数（均有用量回报） | 66 | 53 |
| 供应商输入 / 输出 Token | 39,824 / 8,748 | 33,995 / 7,338 |
| 另列的缓存读取输入 Token | 92,800 | 51,328 |

| 案例类型 | 例数 | 单 Agent 胜 | 路由胜 | 双方通过 | 双方失败 | 未决 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 跨域请求 | 2 | 0 | 0 | 1 | 1 | 0 |
| 多轮会话 | 2 | 0 | 0 | 0 | 2 | 0 |
| 单轮证据不足 | 2 | 1 | 0 | 1 | 0 | 0 |
| 其他单轮 | 16 | 5 | 1 | 6 | 4 | 0 |
| **合计** | **22** | **6** | **1** | **8** | **7** | **0** |

角色集合单列核验为 2/3。两臂针对指定案例重放各一次，同回执和只提交一问一答均为 2/2。分组表的“未决”仅指缺失可评轮次；自动分数对同义改述的误判要通过独立复核诊断。

- **知识存在却未使用。** 在 `queue-code`，路由臂选中了技术角色，工具轨迹为空，答复称无法确认 QX-17 对应的后台页面。单 Agent 检索成功并答出操作卡里的“队列概览”。这例把故障定位到取证前的工具使用决策。
- **规则也会误判。** 在 `statement-amendment`，单 Agent 原文写有“每月 8 日生成”，工具调用命中，也给出了 F-31 和财务复核。冻结日期规则没有容纳数字与“日”之间的空格。本次保留原判，单列这个评分盲点。
- **工具出错时仍可正确回答。** 在 `fault-and-archive`，两臂都记录到沙盒查账失败和知识检索成功，说明账单无法核实，也给出了另一项诉求需要的归档批次号。

运行 ID 为 `servicepilot-pair-66e69eb3`。实测镜像基于历史生产依赖镜像 `d131631` 叠加冻结时的工作区源码，依赖清单相同。镜像 ID 为 `sha256:8d60823a81b8a4a128ef62df4a592974302003c26307177768198338b42ae67a`。沙盒查号解析和账单 Skill 的人工复核说明随后有收尾调整，表中数据归属于该镜像。公开包记录原始报告摘要及模型标识，提供逐条重算材料。

[本轮脱敏证据包](holdout-pair-evidence.json)

### 两个案例的独立 AI 盲读

为区分产品表现和评分器误差，从本轮选了两个有争议的案例，把两臂的四份回答都交给一个独立 Codex 复核者。它只能读取匿名卡片，未看到臂映射、工具轨迹和原分数。复核者逐项给出事实判断、原文引文，并标注操作卡无法支持的额外断言。完成后才解盲并并入工具检查。抽样目的为诊断失败原因，整套自动成绩保留。

| 案例 | 单 Agent 的判断 | 路由 Agent 的判断 |
| --- | --- | --- |
| 岸桥 QX-17 | 两个标注事实均覆盖。复核者指出“清空会丢掉当前任务流水号”超出了操作卡。 | 提醒不要清空，但遗漏页面名称，且将清空定性为不可逆。 |
| 纸舟月结更正 | 三个事实均覆盖。复核确认“每月 8 日”被正则漏判，也指出“更正通常作用于后续出具”缺乏依据。 | 漏掉出账日和表单号，答复称知识库未提供固定出账日，与操作卡冲突。 |

在“事实覆盖且没有额外无依据断言”的盲读标准下，四份回答都没有完整通过；其余 44 份回答未经过这次盲读。可复算为两例双方失败、20 例未决。这是挑选出的两个案例上的 AI 判断，整套仍无人审结论。复算时使用已经解盲的映射文件：

```powershell
python -X utf8 scripts/chat_pair_evidence.py grade ../docs/evaluation/holdout-pair-evidence.json --form ../docs/evaluation/holdout-ai-decisions.json --key ../docs/evaluation/holdout-unblinded-map.json
```

[匿名答复、逐项判断与引文](holdout-ai-decisions.json) · [复核完成后公开的映射](holdout-unblinded-map.json)

## 匿名复核与复跑

### 2026-12-03 冻结的新题

为下一次真实模型验收冻结了 5 个合成场景，每臂 6 轮，共 12 份计划答复。四张新操作卡分别涉及标签机报修、短租押金差额、封签复验和盘点机校准。每臂有 11 项事实和 6 项工具断言。封签追问允许使用上一轮上下文。操作卡未给出到账日的场景接受明确说明证据不足的部分答复，仍要求真实取证；其他场景要求成功完成。[冻结题与逐题规则](../../backend/evaluation/corpora/chat-followup.zh.v1.json)

本组在调用模型前完成冻结。两道押金题共用一张操作卡，跨域题复用沙盒既有订单和已知流水事实；产品操作、问法、场景组合均重新编写。本次聊天回归中“401、403 与重复扣款”的例子使用固定模型，单列为修复验收，该题未纳入这里的新题。题库统一为 LF 换行后的 SHA-256 是 `71f07021870de73fef2f1c6f93d6b95e1e0cdf989e01cb74ac8fd2bd77a3e727`。

首次调用前已用合成正反例核对返款时限、第二笔扣款状态和报修编号的评分方向。预先约定对 5 个场景的全部 12 份计划答复做一次匿名独立 AI 复核，保留自动原判和未决项，并单列复核结果。复核者可见跨域题的只读合成流水卡，应用检索库只接收四张产品操作卡。此复核属于 AI 判断，未经过独立人工标注。尚未执行的轮次没有模型成绩。

有已获准使用的模型后，在 `backend/` 执行下列命令。凭据文件的示例路径指向单独准备的测试配置；第一轮将请求每个场景的两个对照臂，工具循环可能导致多次模型调用。

```powershell
docker build --target production -t servicepilot-zh-followup:local .
python -X utf8 scripts/evaluate_chat_pairs.py --suite followup --image servicepilot-zh-followup:local --provider-env C:/servicepilot-test/provider.env --output data/eval/followup-run.json
python -X utf8 scripts/chat_pair_evidence.py export data/eval/followup-run.json --output data/eval/followup-packet.json
python -X utf8 scripts/chat_pair_evidence.py replay data/eval/followup-packet.json
```

### 创建盲评表

用以下两个命令创建复核表并合并已填判断。只给复核者 `cards.json`，将映射文件留在本地。加 `--case CASE_ID` 可同时抽取该案例的两个臂。复核者可见同会话的上下文、问题、原文答复、相关操作卡和预标规则，不显示臂标签、延迟、Token 或自动分数。答复中的自然措辞有时能暗示对照臂。覆盖事实和指出违规须引用答复原文，每条已判记录须说明理由；留空或不确定计为未决。单纯未见某事实可记录缺失理由。

```powershell
python -X utf8 scripts/chat_pair_evidence.py blind ../docs/evaluation/historical-pair-evidence.json --form data/eval/cards.json --key data/eval/private-map.json
python -X utf8 scripts/chat_pair_evidence.py grade ../docs/evaluation/historical-pair-evidence.json --form data/eval/cards.json --key data/eval/private-map.json
```

已转写的证据包只保留冻结规则所需的工具参数、结果状态、答复、角色、重放结果、延迟及汇总用量。包记录原始报告 SHA-256、模型、镜像和用例身份。报告真实性仍取决于原始执行记录；同一份脱敏报告供读者独立验证评分。历史复核会保留原文引文与理由，并将复核者姓名替换为角色。

下列操作会调用真实模型。需要 Docker、项目依赖、预先配置的模型，以及本机新输出文件名。在 `backend/` 执行：

```powershell
docker build --target production -t servicepilot-zh-holdout:local .
python -X utf8 scripts/evaluate_chat_pairs.py --suite holdout --repeat 1 --image servicepilot-zh-holdout:local --provider-env .env --output data/eval/holdout-run.json
python -X utf8 scripts/chat_pair_evidence.py export data/eval/holdout-run.json --output data/eval/holdout-packet.json
python -X utf8 scripts/chat_pair_evidence.py replay data/eval/holdout-packet.json
```

固定 9 轮 Agent 验收和 24 道检索 fixture 刻意包含漏调或执行失败，用于检验分母及异常路径。英语“实际检索证据／标准证据”回答对照定位检索与生成哪一步丢失事实。上面的中文 /chat 对照使用真实服务及模型，评价的是最终呈现给用户的回答。后台 RAG 候选或证据 ID 的质量应结合独立检索实验分析；工具断言只核对工具名、指定参数及执行状态。
