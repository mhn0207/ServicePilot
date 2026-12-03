# 压测记录与复现

## 实习项目本机复测 · 2026-12-03 · `52dc834`

5,000 片、4 并发时，倒排索引路径的检索 P95 由 **2.451 秒降至 0.958 秒（下降 60.9%）**，前三条结果覆盖的标注证据从 **71.74% 升至 97.83%**，吞吐从 3.828 升至 5.795 次/秒。中位耗时从 683 ms 升至 703 ms，首次构建索引另耗 1.18 秒。120 片和 1,000 片时，索引路径的 P95 较高。两条检索路径各用同一组 24 题预热一次，再计时三轮，三档共完成 432 次计时查询。合成扩池和 23 道有标注的题用于估计证据覆盖。

![即时扫描与倒排索引在三档规模的检索 P95、证据覆盖、中位耗时和吞吐](interview-20261203/retrieval-preview.png)

**真实聊天。** 单个 FastAPI 进程经 Nginx 接入 `deepseek-flash`。1、4、8 并发各请求 24 次，总计 72/72 返回成功，108/108 项工具断言命中。8 并发的 P95 为 4.83 秒，吞吐为每秒 1.875 个成功请求。4 个固定工单的角色集合匹配 72/72。两类复合工单的 36 份答复都带上了未请求的 500 排障建议，规则评分未检查该项。

**路由补测。** 在相同应用源码和模型配置上，先冻结 12 道新题及其预期角色集合，再用独立会话执行。技术 3/3、账单 2/2、复合 2/2、通用 1/1、人工升级 2/2 符合预期。两道只要求处理账单的题提到已解决的 401 或 500，均被额外分配给技术 Agent，该类 0/2。12 次业务响应均成功。这里验证主、辅 Agent 的角色集合，回答质量和样本外表现另行评估。意图识别和编排回归另有 77 项通过。[逐题预期与实际角色](interview-20261203/routing.json)

**重复提交。** 单机两个 API 进程共享 Redis 和 SQLite。64 个请求同时提交同一笔沙盒核验，其中 32 个使用同一会话与请求号，其余 32 个各用独立会话。全部成功，两端核对了 33 个会话，SQLite 最终只有一张核验单。提交成功后停止实例 A，实例 B 对 A 独有的请求返回一致回执，同号换消息返回 HTTP 409。该路径没有发出模型调用。另有 160 项相关回归通过。

[结构化汇总与原始文件校验值](interview-20261203/results.json) · [交互报告 HTML 源文件](interview-20261203/ServicePilot.html)（下载后可离线打开）。

### 复现环境

从仓库根目录运行，使用项目后端虚拟环境、已构建的前端和本地 MiniLM 缓存。原始逐请求数据写入本地忽略目录。真实聊天和独立路由测试会调用 `backend/.env` 配置的模型服务。

```powershell
$py = ".\backend\.venv\Scripts\python.exe"
$stamp = Get-Date -Format yyyyMMdd-HHmmss
$image = "servicepilot-interview:local"
docker build --target production -t $image backend
& $py -X utf8 backend/scripts/benchmark_knowledge.py --pools 120 1000 5000 --concurrency 4 --rounds 3 --output "backend/data/eval/retrieval-$stamp.json"
& $py -X utf8 backend/scripts/benchmark_chat_http.py --image $image --provider-env backend/.env --count 24 --search-seconds 30 --output "backend/data/eval/chat-$stamp.json"
& $py -X utf8 docs/benchmarks/interview-20261203/run_retry.py --image $image --output "backend/data/eval/dual-retry-$stamp.json"
& $py -X utf8 docs/benchmarks/interview-20261203/verify_routing.py --image $image --provider-env backend/.env --output "backend/data/eval/routing-$stamp.json"
```

## 实习项目本机验收 · 2026-12-03 · `a31b36f`

### 检索速度和证据覆盖

在 5,000 个知识片段和 4 并发下，使用倒排索引后，P95 从 2.54 秒降到 1.08 秒（降低 57.3%），吞吐提高 30.3%，前三条结果覆盖的标注证据提高 21.74 个百分点。P95 表示 95% 的计时样本在该时间内完成。这一收益集中在慢查询，典型查询的中位数反而增加了 114 毫秒。

![三档规模的检索尾延迟、中位数、吞吐和证据覆盖率](local-20261203/retrieval.png)

| 片段数 | 中位耗时，扫描 → 索引 | P95，扫描 → 索引 | 每秒查询数，扫描 → 索引 | 前三条证据覆盖率，扫描 → 索引 |
| ---: | ---: | ---: | ---: | ---: |
| 120 | 280 → 447 ms | 644 → 573 ms | 12.210 → 9.018 | 86.96% → 95.65% |
| 1,000 | 367 → 982 ms | 889 → 1,195 ms | 8.097 → 4.095 | 65.22% → 80.43% |
| 5,000 | 749 → 863 ms | 2,539 → 1,083 ms | 3.569 → 4.652 | 71.74% → 93.48% |

同一数据池、同一组问题、同一个本地 MiniLM 向量模型和 ChromaDB，交替测两条现有检索路径。即时扫描按正文中的词项找候选，倒排索引同时考虑标题和正文，预选最多 200 个词面候选，再与向量结果融合。测量覆盖查询向量计算、Chroma HTTP 和发布状态核验。索引初次构建另计，5,000 片耗时 1.46 秒。这是两种候选策略的对照，端到端聊天有独立的测量。[检索实现](../../backend/tooling/knowledge_base.py#L388) · [原始汇总与计数缓存对照](local-20261203/retrieval/summary.json)

每组 24 题先预热一轮，再计时三轮，6 组共完成 432/432 次正式查询。每轮有 23 题带证据标注，覆盖率按每题前三条结果找回的证据组比例取平均。三个 5,000 片计时轮次中，索引的 P95 均较低。1,000 片虽然整体覆盖率上升，单看验证集 7 道有标注的问题，覆盖率从 92.86% 降到 85.71%。题集使用合成干扰材料，证据标签尚待独立人工复核。测试机为 Windows 11、Ryzen 9 7945HX、Python 3.12.3，Docker 可用 32 个逻辑核和约 7.6 GiB 内存，ChromaDB 0.5.23。完整计时在本轮真实聊天结束后进行。[逐轮和分组核验](local-20261203/retrieval/verification.json) · [题集范围](../../backend/evaluation/corpora/public_zh_expanded.v1/suite.json)

### 更新频繁的知识文档

正常检索会查候选文档最近发布的版本。当前实现从 Chroma 拉取这些文档的全部发布记录，在应用中挑最新的一条。为验证这个开销，在同一集合里构造三批各 32 篇文档，分别给每篇保留 1、10、50 个版本。三批交错计时，均预热 1 次、测 30 次，每次都核对最新版本。计时只包含 `PublicationJournal.heads` 读取和挑选版本的过程。[实现](../../backend/tooling/knowledge_publications.py#L75) · [独立基准脚本](../../backend/scripts/benchmark_publication_history.py)

| 每篇发布次数 | 数据库匹配行数 | 应用返回的最新记录 | P50 | P95 |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 32 | 32 | 9.52 ms | 12.80 ms |
| 10 | 320 | 32 | 23.77 ms | 32.46 ms |
| 50 | 1,600 | 32 | 89.96 ms | 117.94 ms |

三档都正确取回最新版本，但高更新组为同样 32 条结果多读了 1,568 行。如果项目后续支持频繁修改知识，优先验证能否直接查当前发布版本，同时保留发布失败、删除和并发写入的正确性。[实验摘要](local-20261203/publication-history.json)

### 真实聊天与重复请求

在单个 API 进程前使用 Nginx，连接独立的 Redis、ChromaDB、SQLite 沙盒和真实的 `deepseek-flash`。登录排障、账单核对、登录加账单、权限加账单这四种合成工单分别以串行和四并发各跑一遍。每个新请求都使用独立会话，收到答复后，用相同会话、消息和请求编号再发一遍。计时从 HTTP 客户端发出请求开始，到收到完整回执为止。

| 请求条件 | 新请求耗时范围 | 已完成请求重发耗时范围 | 自动答题检查 | 预期工具命中 |
| --- | ---: | ---: | ---: | ---: |
| 串行，4 题 | 3.15–7.27 秒 | 7.44–8.43 毫秒 | 4/4 | 6/6 |
| 四并发，4 题 | 2.75–4.93 秒 | 14.07–17.05 毫秒 | 4/4 | 6/6 |

![四种客服问题的首次答复与同号重发耗时](local-20261203/chat/replay.png)

8 份重发回执与原件完全一致，每个会话只提交一问一答。8 个新请求合计 34 次模型调用收到供应商用量，重发期间服务进程新增模型调用为 0。另将同一沙盒核验请求同时发出 8 次，所有返回一致，最终会话只提交一轮、SQLite 只有 1 张核验单。同编号更换消息返回 HTTP 409。串行先跑，四并发后跑，每档只有 4 个样本，期间同机也在运行离线回归。这个实验验证回执取回与重复写入保护，持续吞吐上限仍需长时间定速测试。[逐题耗时与断言](local-20261203/chat/summary.json) · [真实调用与重放脚本](local-20261203/chat/run.py)

**答复质量有一个自动检查漏掉的问题。** 8 轮共有 20 项预设事实、12 项工具断言，全部命中。但 4 份复合答复都把 401、403、500 的整段排障材料贴给了用户，每次问题只问其中一个状态码。格式器会把整个命中片段作为排障依据交付。另用固定候选验证了设备码 `BK-71` 的情况：将快递签收规则排在校准卡前，格式器输出“快递由前台签收”并判定排障完整，调换顺序才输出正确的校准操作。前者来自真实 HTTP 样本，后者验证了给定排序下的代码行为。优先补“引用哪条操作、无关内容是否混入、没有合适材料时是否说明缺证据”的断言。[排障答复选择](../../backend/agents/sandbox_tools.py#L79)

**回归与模型质量。** Windows 原生 Python 3.12.3 全量后端 768 项通过，1 项因缺少创建符号链接权限跳过。前端 Node 24.14.0 的 78 项测试通过，生产构建成功，仓库 CI 配置使用 Node 22。本轮还离线复算了仓库冻结的 22 个留出场景，每种架构 24 轮。单 Agent 自动通过 16 轮，路由方案通过 9 轮，中位耗时分别为 4.01 秒和 3.28 秒。路由方案在这组题上回复更快，也漏掉了更多预期工具调用。[历史模型对照与原文](../evaluation/README.md)

### 浏览器提交核验后断线，再刷新

在真实 Chrome 工作台以普通客户身份提交 `确认提交退款核验 ORD-20261024`。测试代理转发进度，在后端已写入核验单、已生成最终答复但尚未将它送给浏览器时，重置这条连接。Chrome 报 `net::ERR_CONNECTION_RESET`，工作台显示「重试此请求」。同一标签页刷新后，历史接口先返回 401。填回原 ServicePilot 访问令牌，工作台就自动恢复了原答复，期间额外提交聊天请求 0 次。[断线页面](local-20261203/browser-recovery/01-disconnected.png) · [刷新并恢复身份后的页面](local-20261203/browser-recovery/02-restored.png)

随后输入原文，点击「恢复上次请求」。服务端报告 `replayed`，原请求编号和完整回执均一致，页面仍只有一问一答。本轮使用独立的 Nginx、FastAPI、Redis 和 SQLite 沙盒。数据库在提交前、已提交但回执未送达、刷新恢复后、显式取回后分别有 **0、1、1、1** 张核验单。只读复查了原单号、订单归属、待人工核验状态、Redis 中的一份回执及两条消息。[工作台取回原回执](local-20261203/browser-recovery/03-original-receipt.png) · [逐项证据](local-20261203/browser-recovery/evidence.json)

复跑时从仓库根目录执行。先按项目说明构建前端，准备好本机 Chrome 和可由 Node 加载的 Playwright（例如把已安装它的 `node_modules` 目录设为 `NODE_PATH`）。启动器复用本机后端的模型配置，每次新建空库和临时客户身份，退出时移除测试容器。输出目录需使用新名称。

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
docker build --target production -t servicepilot-browser-check:local backend
backend/.venv/Scripts/python.exe -X utf8 docs/benchmarks/local-20261203/browser-recovery/reproduce.py --image servicepilot-browser-check:local --output "backend/data/eval/browser-recovery-$stamp"
```

### 复跑本轮实验

在仓库根目录打开 PowerShell，使用已准备好的后端虚拟环境、Docker 镜像和本机 MiniLM 缓存。原始输出写入忽略跟踪的 `backend/data/eval/`。下文用时间戳保护以前的测量记录。

```powershell
$runStamp = Get-Date -Format yyyyMMdd-HHmmss
$py = ".\backend\.venv\Scripts\python.exe"
& $py -X utf8 backend/scripts/benchmark_knowledge.py --pools 120 1000 5000 --concurrency 4 --rounds 3 --output "backend/data/eval/retrieval-$runStamp.json"
& $py -X utf8 backend/scripts/export_benchmark_summary.py "backend/data/eval/retrieval-$runStamp.json" "backend/data/eval/retrieval-summary-$runStamp.json"
& $py -X utf8 backend/scripts/benchmark_publication_history.py --output "backend/data/eval/history-$runStamp.json"
```

复跑真实聊天使用 `backend/.env` 配置的模型服务，会产生模型调用费用。先按项目说明生成前端 `dist/`，再使用与当前检出一致的镜像。此脚本会校验容器里的应用源码。

```powershell
docker build --target production -t servicepilot-local-verify:rerun backend
& $py -X utf8 docs/benchmarks/local-20261203/chat/run.py --image servicepilot-local-verify:rerun --provider-env backend/.env --raw "backend/data/eval/chat-$runStamp.json" --summary "backend/data/eval/chat-summary-$runStamp.json"
```

## 当前发布记录下的读取开销 · 2026-12-03

Windows 客户端连接本机独立的 Redis 7 和 ChromaDB 0.5.23，使用本地 MiniLM。合成池中每份文档都有独立的发布记录，片段按版本存放，读取时调用应用的发布可见性检查。一次性批量装载用于准备数据，计时从搜索入口开始。底稿基于 `6fc0364` 加工作区改动，摘要中保留测量脚本及检索实现的 SHA-256。[聚合结果](knowledge-publication-20261203.json) · [构造数据和测量的脚本](../../backend/scripts/benchmark_knowledge.py)

摘要中的源码哈希按测量时本机文件的原始字节计算。Git 会转换文本换行。六个文件均核对过归一化后的源码，其中 `retrieval_ranking.py` 在测量机上有混合换行，其统一为 LF 后的 SHA-256 为 `e1467a8b268b8fec6fdec3f43fbce5f8582c7f6765134b924cb2f460ba449dd6`。

每条路径以 4 并发处理同一组 24 道题，预热后计时 3 轮，共 72 次查询。每轮有 23 题带证据标注。Recall@3 按题计算前三条结果覆盖的证据组比例，再对这些题取平均。P95 表示 95% 的观测耗时不超过该值。

| 片段数 | 即时扫描 Recall@3 → 倒排索引 | 即时扫描 P95 → 倒排索引 P95 | 倒排索引中发布检查 P95 |
| ---: | ---: | ---: | ---: |
| 120 | 86.96% → 95.65% | 601 → 721 ms | 297 ms |
| 1,000 | 65.22% → 80.43% | 888 → 1,464 ms | 684 ms |
| 5,000 | 71.74% → 93.48% | 3,624 → 1,596 ms | 769 ms |

5,000 片时，索引用额外内存和初次构建开销换来更好的证据覆盖和较低的尾延迟。两个较小的池里，覆盖提升但尾延迟增加。同一主机也运行了工程验收，绝对毫秒数只作本次测量记录。这里的计时包括查询向量、Chroma HTTP 和可见性检查，未经过聊天、网关或模型。独立的计数实验每组再读 20 次，5,000 片的稳定 Redis 版本缓存 P95 为 2.95 ms，逐次重新扫描为 1,159 ms。

## 旧发布格式的测量 · 2026-12-02

2026-12-02 在 Windows 客户端、本机 Docker Redis 7 和 ChromaDB 0.5.23 上，对带发布版本的片段做了两项测量。下文的 P95 是把样本从快到慢排序后，第 95 百分位的耗时。完整聊天还涉及意图识别、模型和工具，以下耗时只覆盖知识库操作。[本次聚合记录](knowledge-publication-20261202.json)

这次测量使用文档第 0 片标记已发布版本。后续版本改用独立的 Chroma 发布记录，下面的延迟数据对应测量时的实现。复跑命令会测量当前检出代码。

**统计已发布的片段数**。一次文档更新可能留下待清理的旧片段，因此直接数数据库里的行会高估数量。未缓存时需要分页读取元数据，再按文档的已发布版本筛选。现在每次读取 Redis 的共享版本，同一版本的后续查询可复用计数。版本发生变化时重新扫描，写入中或读不到版本时也直接扫描。下表每组先记录一次首次读取，再测 20 次，各次返回值都和已发布片段数一致。

| 片段数 | 每次全量扫描 P95 | 稳定版本首次读取 | 稳定版本重复读取 P95 |
| ---: | ---: | ---: | ---: |
| 1,000 | 85.08 ms | 73.65 ms | 1.48 ms |
| 5,000 | 547.64 ms | 525.26 ms | 2.05 ms |

**检索答复所需的证据**。两条路径都先用 MiniLM 生成查询向量，再结合词面证据。即时扫描使用 Chroma 的正文条件，倒排索引用进程内索引选最多 200 个词面候选。两组都要检查候选片段是否属于已发布版本。24 道冻结题每题预热一次，计时三轮，每个规模和路径各 72 次，以 4 并发运行。23 道题参与证据评分，Recall@3 表示前三个结果找回标注证据组的比例，按题取平均。

| 片段数 | 检索路径 | 检索 P50 / P95 | 其中发布版本检查 P95 | Recall@3 |
| ---: | --- | ---: | ---: | ---: |
| 1,000 | 即时扫描 | 288 / 798 ms | 314 ms | 65.22% |
| 1,000 | 倒排索引 | 852 / 1,054 ms | 454 ms | 80.43% |
| 5,000 | 即时扫描 | 828 / 3,019 ms | 1,070 ms | 67.39% |
| 5,000 | 倒排索引 | 1,054 / 1,309 ms | 569 ms | 97.83% |

5,000 片时，倒排索引提高了前三条结果的证据覆盖率，最慢一批查询的耗时下降，中位耗时上升。发布检查需要额外向 Chroma 取文档当前版本，这笔开销仍在。11 月 25 日同规模倒排索引的 P95 为 604 ms，使用较早的存储格式和代码。本次索引独立重建，主机同时运行过项目回归。跨日期的绝对耗时受机器负载及近邻索引构建影响，不能直接归因为某个改动。[历史检索摘要](retrieval-20261125.json)

## 聊天并发的历史测量

2026-11-25 在提交 `d131631` 上，单个 API 进程经 Nginx 接受 `deepseek-flash` 真实请求。四个合成场景各跑六次，每档 24 轮，三档共 72 轮。全部 72 轮业务成功，108 个预期工具断言全部命中。8 并发的 P95 为 5.88 秒，吞吐每秒 1.50 个成功请求。同一请求的 8 次并发重发取回相同回执，仅提交一轮历史记录。摘要保留场景、分母、延迟、模型用量和原始报告摘要值。[历史并发摘要](chat-load-20261125.json)

## 复跑

从仓库的 `backend/` 目录运行，使用已安装 `requirements.txt` 的 Python 3.12 环境。数据和容器以每次运行的独立名称创建。原始输出须使用新文件名。

知识库基准使用本地 MiniLM 缓存。初次准备时可用以下命令下载模型、拉取依赖镜像，随后测量不调用聊天模型。

```powershell
python -c "from chromadb.utils.embedding_functions import DefaultEmbeddingFunction; DefaultEmbeddingFunction()(['warmup'])"
docker pull chromadb/chroma:0.5.23
docker pull redis:7-alpine
python -X utf8 scripts/benchmark_knowledge.py --pools 120 1000 5000 --concurrency 4 --rounds 3 --output data/eval/knowledge-run.json
python -X utf8 scripts/export_benchmark_summary.py data/eval/knowledge-run.json data/eval/knowledge-summary.json
```

下列聊天压测会使用 `.env` 配置的模型服务并产生费用。它先预热，分别运行 1、4、8 并发，再核对回执、工具轨迹和知识缓存。总调用量还取决于每轮 Agent 使用的工具。查看已有结果可以直接打开上面的摘要。

```powershell
cd ../frontend
npm ci
npm run build
cd ../backend
docker pull redis:7-alpine
docker pull chromadb/chroma:0.5.23
docker pull nginx:alpine
docker build --target production -t servicepilot-load:local .
python -X utf8 scripts/benchmark_chat_http.py --image servicepilot-load:local --provider-env .env --count 24 --search-seconds 30 --output data/eval/chat-load-run.json
python -X utf8 scripts/export_benchmark_summary.py data/eval/chat-load-run.json data/eval/chat-load-summary.json
```
