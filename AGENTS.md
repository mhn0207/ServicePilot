# ServicePilot 项目协作指南

ServicePilot 是带工具调用、会话记忆与离线评测的企业客服助手。`backend/` 是 Python 服务，`frontend/` 是 Vue 工作台。

## 1. 工作入口与边界

- 动手前看本次任务说明、根 `README.md` 和 `git status`。改聊天、账单或评测时查 `backend/README.md`；改工作台或网关连接时查 `frontend/README.md`。已知故障与对应回归用例见第 3 节。
- 在当前仓库和用户批准的批次内修改，保留工作区已有改动。不要执行 `git reset --hard`，不要操作相邻旧项目、旧数据库或旧 Docker 卷。只有用户明确要求时才能提交、推送或线上部署。
- 改接口、配置或工具资源时，保留 `SERVICEPILOT_*` 与 `ZHIYING_*` 环境变量、`/api/servicepilot` 与 `/api/zhiying` 网关前缀、`servicepilot://` 与 `zhiying://` 资源标识，以及 `window.__SERVICEPILOT_CONFIG__` 前端配置入口。鉴权与失败时的行为也要保持兼容。
- 文档跟踪范围以 `.gitignore` 为准。运行报告放 `backend/data/eval/`，真实环境配置与数据库文件留在本地。排查本机代理或长压测的历史问题时，可查看本地 `AGENTS.local.md`（如果存在）。

## 2. 开发与验证

- 后端使用 Python 3.12。在 `backend/` 目录运行以下 PowerShell 命令。使用项目虚拟环境，Windows 下运行 Python 脚本和安装依赖时带 `-X utf8`。首次准备测试环境时安装 `requirements-dev.txt`。

  ```powershell
  .\.venv\Scripts\python.exe -X utf8 -m pip install -r requirements-dev.txt
  ```

  ```powershell
  .\.venv\Scripts\python.exe -X utf8 -m pytest tests -q
  ```

- 前端使用 Node.js 22。在 `frontend/` 目录首次安装依赖时运行 `npm ci`，前端验证运行 `npm test` 和 `npm run build`。以本次实际输出报告测试数量与结果。完整检查入口见 `.github/workflows/ci.yml`。
- 先跑能覆盖本次变化的用例。涉及共享接口、鉴权或新旧协议兼容时扩大回归范围，交付前确认所需的全量回归通过。
- 修改聊天重试或账单核验时，用 `backend/tests/test_chat_reliability.py` 检查同一请求重放后能取回原结果，并核对同一笔核验在数据库中只生成一张核验单。
- 单元测试使用固定样例和模拟依赖，不读取真实 `.env`、不访问公网。`backend/tests/conftest.py` 拦截 dotenv 加载。真实模型试验单独验收，默认不调用收费模型，不读取真实 `.env` 中的密钥。离线模拟与在线实测分开汇报，召回率、延迟和 Token 消耗只报告实际测得的数据。

---

## 3. 已核实的工程避坑记录 (Pitfalls & Gotchas)

- **主动记录踩坑**：开发、排错、验收或发布时，遇到可复现且可能再次影响项目的坑，确认后主动在本节补记。写清触发条件、实际表现、已确认的原因或待验证的假设、修正方法和回归入口，并标明已修复或待处理。优先更新已有同类条目，证据脱敏后再引用。

### 3.1 意图识别与实体抽取 (`backend/core/intent_recognizer.py`)
- **切换订单（已修复）**：带历史的请求“改查 ORD-20261023 的流水”应识别新的裸单号并清理旧金额、日期和来源。同一个沙盒单号仅大小写不同应沿用已有信息。回归入口为 `tests/test_entity_corrections.py` 和 `tests/test_chat_reliability.py` 的多轮换单用例。
- **裸数字正则误伤金额与客服热线**：
  - **坑点**：原先 `_extract_entities` 使用 `re.findall(r"\b([45]\d{2})\b", message)` 抽取错误码，会把用户消息中的 `"500元"`、`"500块"`、`"400客服"` 误判为 HTTP 错误码 `500` / `400`，进而导致 `AgentOrchestrator._domain_scores` 给 `TechnicalAgent` 额外加 `+0.2` 分，干扰账单/退款路由。
  - **规范**：抽取错误码时必须结合 `core.amount_entities.AMOUNT.finditer(message)` 剔除金额字符区间，排除 `元|块|rmb|cny|usd|美元|客服|热线|电话|分|天|小时` 等后缀，且无显式前缀（如 `错误码`/`HTTP`/`报错`）的三位数字必须要求邻近上下文窗口包含技术故障关键词才可入列。

- **路由与实体校验复用**：即使实体没有错误码，路由用裸 `401` 和 `500` 判定协作仍会给金额问题误加技术 Agent。意图模式和路由共用 `extract_error_codes()`，并检查主 Agent、协作 Agent 和状态合并后的金额。复现入口为 `tests/test_intent_routing.py`。
- **短路与失败融合**：向量确认窗口到期后复用正在执行的向量请求，再启动意图 LLM。可用分支归一化后仍按组得分阈值判断，弱向量不能因 LLM 失败直接决定意图。带历史、否定或复合请求保留完整识别。回归覆盖向量分歧、超时窗口和缓存按历史隔离。

### 3.2 会话记忆压缩与幂等存储 (`backend/memory/conversation_memory.py`)
- **`_store_episodic` 的函数签名与调用时机受单测严格约束**：
  - **坑点**：
    1. 原先 `doc_id = hashlib.md5(f"{user_id}{conv_id}{time.time()}".encode()).hexdigest()` 使用时间戳且调用 `self._episodic.add`，在重试时可能产生重复情景记忆片段。
    2. `tests/test_llm_utils.py` 校验 `_store_episodic(user_id, conv_id, text, summary)` 的调用及摘要参数。`tests/test_chat_reliability.py::test_concurrent_compression_commits_only_one_snapshot` 校验两个压缩任务竞争时只有获胜快照触发首次归档。
  - **规范**：保留首次归档与成功提交的快照之间的关联。现有写入使用基于 `{user_id}:{conv_id}:{sha256(text)[:16]}` 的确定性 `doc_id`，优先使用 `upsert`。
- **归档失败恢复（已修复）**：Redis 已裁剪、Chroma 写入失败时，单靠确定性文档 ID 无法重建归档输入。摘要、裁剪和待归档入队现在同属一个 Redis 事务。Chroma upsert 成功后才确认待办。写失败或确认前中断时，同一会话下次后台维护会按提交顺序补写，无需重新生成摘要。待办不随工作记忆的 24 小时 TTL 过期；会话没有再次维护时，待办会继续保留。回归入口为 `tests/test_chat_reliability.py` 的情景归档、并发压缩和新增消息保留用例。

### 3.3 多 Agent 编排与并行状态隔离 (`backend/agents/agent_orchestrator.py`)
- **`run_parallel` 共享可变 `Request` 导致并发状态污染**：
  - **坑点**：`Request` dataclass 中的 `tool_attempts: List` 和 `unsafe_tool_calls: set` 是可变引用。若 `run_parallel` 直接将同一个 `req` 传给多个并发协程 `[self._execute(req, at) for at in agent_types]`，各分支会并发读写同一个列表与集合。
  - **规范**：在 `run_parallel` 中使用 `dataclasses.replace(req, tool_attempts=[], unsafe_tool_calls=set(req.unsafe_tool_calls))` 为每个分支创建隔离副本，待 `asyncio.gather` 结束后再将各分支的 `tool_attempts` 与 `unsafe_tool_calls` 合并回主 `req`。
- **`AgentStats.routing_score` 在线表现迟钝**：
  - **坑点**：若只用累计 `self.success_rate` 和 `self.avg_ms`，历史请求基数大时近期连续超时/失败无法及时反映到同池实例选择上。
  - **规范**：`routing_score()` 应结合 `self.recent()`（5 分钟滑窗），当滑窗存在样本时按滑窗与累计加权计算（`recent_n >= 3` 时滑窗权重 0.7）。

### 3.4 检索知识库与离线评测边界 (`backend/tooling/` & `backend/evaluation/`)
- **文档更新中断（已修复）**：缩短同名资料时，原地覆盖首片再删除旧尾片会在清理失败后留下混版。现在暂存新版后续片段，切换第 0 片发布整版，最后清理。词面和向量读取核对发布版本；跨发布的查询改写结果以原查询重新读取。回归入口为 `tests/test_lexical_index.py` 和 `tests/test_tool_manager.py`。
- **Chroma 距离转相似度的负值边界**：
  - **坑点**：ChromaDB 默认 L2 或余弦距离在远距离候选上可能返回 `dist > 1.0`，直接 `1.0 - dist` 会出现负数 `score`。
  - **规范**：集合统一声明 `metadata={"hnsw:space": "cosine"}`，且检索分数计算使用 `round(max(0.0, min(1.0, 1.0 - float(dist))), 4)` 钳制在 `[0.0, 1.0]`。
- **离线评测与知识快照约束**：
  - `KnowledgeBase` 初始化会尝试连接 Chroma 并在开发模式下自动导入示例文档；**离线评测脚本不得实例化 `KnowledgeBase`**，应直接复用 `tooling/knowledge_chunks.py` 中的纯函数。
  - 知识快照模型必须保留原文、标题、显式 `document_id` 中的空白字符，严禁对这些字段开启 Pydantic `strip_whitespace`，否则计算的 SHA-256 内容版本与入库版本会不一致。
  - 冻结快照哈希包含文档序列化字段。旧文档默认 `legacy`，序列化时省略该默认值；否则即使片段完全一致，知识哈希也会改变。新切块策略必须进入文档身份，旧片段的归属迁移只在 `legacy` 内进行。同一原文混合导入时，检查两种模式的证据 ID 都与离线快照匹配。复验入口为 `tests/test_knowledge_base.py` 和 `scripts/evaluate_retrieval_strategies.py --validate-suite`。
  - 列表代码围栏（已修复）：列表标记后同行开启时，旧切块器可能把代码行的 `#` 当成标题。列表缩进续行开启时，退出列表可能隐式关闭围栏，必须让下一节标题重新进入章节扫描。列表外四空格缩进的标记属于缩进代码。回归入口为 `tests/test_knowledge_base.py` 的列表围栏和缩进标记用例。已导入的受影响 Markdown 文档可用同名原文重传，重新生成片段。
  - 列表续行标题（已修复）：列表中缩进两到三格的 ATX 标题曾被当作文档标题，拆开列表并污染后续章节路径。先根据缩进更新列表层级，退出列表后才把标题加入文档级章节路径。回归入口为 `tests/test_knowledge_base.py::test_markdown_list_headings_stay_inside_the_list`。已入库的受影响文件可用同名原文重传。
  - `evaluation/corpora/agent.suite.v1.json`、`evaluation/corpora/agent.cases.v1.json` 及 `evaluation/fixtures/` 下的 Agent 固定记录用于 `agent-dev-v1` 离线验收。模拟执行失败和部分覆盖用例用于检验评分分母与失败拦截，按各用例预期判定。
  - Windows 的 `asyncio` 事件循环内部使用本地 `socketpair`；在离线测试中做网络隔离时，应拦截 `httpx.HTTPTransport` / `AsyncHTTPTransport`，不要在运行 `asyncio` 的进程里一刀切拦截所有底层 `socket.connect`（子进程独立审计除外）。
- **扩池实验的可比性**：先核对冻结哈希、正例证据组和强负例的产品或套餐适用范围。A/B 在同池、同 split、同预算下配对，跨池结果按各自的配对报告查看。真实 ONNX 和 synthetic 分开记录。扩池实测中 B 在 dev 多找回两题，validation 主指标持平。最终 Top-K 漏证据时，先检查融合前候选的片段 ID，再判断该改召回还是重排。复现入口见 `backend/README.md` 的「本地检索记录」。
- **词面耗时与候选截断要同时测**：在合成扩池的 HTTP 实测中，词面候选获取成为主要耗时。取消 200 条上限后，原谓词可找回被截断的证据组；同候选按 ID 读取的对照只用于估计候选查找的优化空间。索引接入前需验证固定预算下的召回和增删改后的跨进程一致性。复现入口与原始数据见 `backend/data/eval/lexical-benchmark-20261118/`。

### 3.5 账单沙盒与真实模型验收
- **单域流水事实（已修复）**：自然语言查账成功后，单域路径曾直接显示与 SQLite 流水相反的模型总结。单域和跨域共用确定性流水渲染。回归用例 `tests/test_chat_reliability.py::test_single_domain_chat_preserves_verified_ledger` 同时核对金额、已入账、预授权及回执重放。

- **工具可用与实际调用要分别验收**：真实模型曾把合法的 `ORD-20261024` 判断为格式不符，只查了知识库。工具契约和账单 Skill 明确 `ORD-` 加 8 位数字的格式后，同一句话复验通过。验收要看 `query_sandbox_order_ledger` 的工具名、订单参数、成功状态及最终金额解释，覆盖「已入账」和「预授权冻结」。
- **工具成功与合并回复要分别验收**：并行技术与账单请求中，曾出现账单工具成功但合并回复漏掉两笔流水事实。检查最终回复是否保留各分支核实的事实，单 Agent 的验收结果只覆盖单 Agent 路径。并行回复的事实保留仍有已知缺口。
- **业务写入与聊天回执各自有幂等边界**：Redis 回执可处理同一聊天请求重放。换会话或请求 ID，仍由 SQLite 的订单唯一约束保证同一核验申请返回原单号。回归覆盖 SQLite 提交后 Redis 回执失败、并发确认和按单号查询，并直接核对数据库行数。测试用例在 `backend/tests/test_chat_reliability.py`。

### 3.6 SSE 阶段、断流与重试

- **阶段埋点和聊天事务保持独立**：`/chat` 与 `/chat/stream` 共用 `_run_chat()`。阶段事件取自实际执行点，`final` 在会话与回执提交后发出。一次全量回归发现单路埋点提前读取并行路由的 `agent_types`，破坏了原先只提供 `primary_agent` 的测试替身。单路从 `primary_agent` 取值，并行分支使用实际路由列表。
- **连接结束与事务完成分开验证**：断流后原轮次在既有租约和超时内继续收尾。同一消息、会话和 `client_request_id` 重试应取回原回执。测试至少覆盖 SQLite 已写、Redis 尚未提交时断开，并核对只有一条核验记录和一问一答。工作台还应验证重试保留请求 ID、替换失败提示、切换会话后旧阶段无法覆盖新界面。
- **区分 HTTP 失败与流内失败**：鉴权和参数错误用 HTTP 状态返回，开流后的处理错误走 `error` 事件。工作台仅在流接口返回 HTTP 404/405 时回退旧路由。流内错误或提前结束按原请求语义处理。解析测试覆盖跨网络分片的 UTF-8 与事件边界。检查是否实时抵达时，用实际 HTTP 流记录阶段和 `final` 的到达时刻，再看工作台显示。

### 3.7 本地验收与分批提交

- **上游换 IP 后网关要自动恢复（已修复）**：只重建后端时，曾出现后端健康为 200、网关持续 404。Compose 的各个 Nginx 入口通过 Docker DNS 动态解析上游。回归入口为 `backend/tests/verify_gateway_recovery.py`，同时检查查询参数、新旧 API 前缀与网关启动时间。Prometheus 验收应检查应用 target 为 `up`，Compose 令牌路径以 `SERVICEPILOT_METRICS_TOKEN_PATH` 为先，旧名作后备。

- **本地依赖用独立实例**：Docker Desktop 显示运行与 Linux 引擎就绪是两件事，使用 `docker info` 和服务 `/health` 确认。真实验收使用独立 Redis、Chroma、SQLite 路径及回环端口。验收后只停止本次启动的实例。采用真实模型时先核对当前授权，运行证据保留请求 ID、阶段、必要工具返回和数据库断言。
- **共用文件按批次拆分时验证暂存区**：账单与 SSE 同时修改 `api/main.py` 和可靠性测试，整文件暂存会提前带入后一批的依赖。查看 `git diff --cached`，必要时把暂存区导出到独立目录跑该批测试。批准推送后再核对远端分支提交与本地 HEAD。
