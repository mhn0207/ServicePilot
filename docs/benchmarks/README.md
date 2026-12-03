# 压测记录与复现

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
