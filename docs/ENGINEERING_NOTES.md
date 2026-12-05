# ServicePilot 工程避坑记录

- **主动记录踩坑**：开发、排错、验收或发布时，遇到可复现且可能再次影响项目的坑，确认后主动在本节补记。写清触发条件、实际表现、已确认的原因或待验证的假设、修正方法和回归入口，并标明已修复或待处理。优先更新已有同类条目，证据脱敏后再引用。

## 意图识别

涉及目录或文件 `backend/core/intent_recognizer.py`。

- **切换订单（已修复）**：带历史的请求“改查 ORD-20261023 的流水”应识别新的裸单号并清理旧金额、日期和来源。同一个沙盒单号仅大小写不同应沿用已有信息。回归入口为 `tests/test_entity_corrections.py` 和 `tests/test_chat_reliability.py` 的多轮换单用例。
- **裸数字正则误伤金额与客服热线**：
  - **坑点**：原先 `_extract_entities` 使用 `re.findall(r"\b([45]\d{2})\b", message)` 抽取错误码，会把用户消息中的 `"500元"`、`"500块"`、`"400客服"` 误判为 HTTP 错误码 `500` / `400`，进而导致 `AgentOrchestrator._domain_scores` 给 `TechnicalAgent` 额外加 `+0.2` 分，干扰账单/退款路由。
  - **规范**：抽取错误码时必须结合 `core.amount_entities.AMOUNT.finditer(message)` 剔除金额字符区间，排除 `元|块|rmb|cny|usd|美元|客服|热线|电话|分|天|小时` 等后缀，且无显式前缀（如 `错误码`/`HTTP`/`报错`）的三位数字必须要求邻近上下文窗口包含技术故障关键词才可入列。

- **路由与实体校验复用**：即使实体没有错误码，路由用裸 `401` 和 `500` 判定协作仍会给金额问题误加技术 Agent。意图模式和路由共用 `extract_error_codes()`，并检查主 Agent、协作 Agent 和状态合并后的金额。复现入口为 `tests/test_intent_routing.py`。
- **历史错误码触发多余协作（已修复）**。用户说明 401 已恢复、不用排查，或 500 已由同事处理、这轮只问发票时，整条消息里的错误码曾触发额外的技术 Agent。领域排除现在同时检查故障已解决或明确拒绝排查，以及随后只处理账单的指示。账单指示之后新增的技术请求仍可触发协作，包括「登录不上，帮我看下」这类没有错误码的口语请求。技术分支按新诉求检索，查账答复保留当轮排障步骤与已核实流水。回归见 `tests/test_agent_orchestrator.py::test_resolved_technical_incident_with_current_billing_scope` 和 `tests/test_chat_reliability.py::test_new_login_incident_retrieves_evidence_before_merging_ledger`。[修复前真实 API 记录](benchmarks/interview-20261203/routing.json)
- **短路与失败融合**：向量确认窗口到期后复用正在执行的向量请求，再启动意图 LLM。可用分支归一化后仍按组得分阈值判断，弱向量不能因 LLM 失败直接决定意图。带历史、否定或复合请求保留完整识别。回归覆盖向量分歧、超时窗口和缓存按历史隔离。

## 会话记忆

涉及目录或文件 `backend/memory/conversation_memory.py`。

- **会话失锁后迟到的提交（已修复）**。租约提前失效时，另一进程可能已经提交同一请求，原进程尚未到续租检查时刻。Redis 现在在同一次脚本执行里核验持有者令牌、写入历史与回执。旧进程的成功答复和失败标记都会被拒绝。回归见 `tests/test_concurrency.py::test_lost_conversation_lease_cannot_replace_turn_or_trace`。
- **`_store_episodic` 的函数签名与调用时机受单测严格约束**：
  - **坑点**：
    1. 原先 `doc_id = hashlib.md5(f"{user_id}{conv_id}{time.time()}".encode()).hexdigest()` 使用时间戳且调用 `self._episodic.add`，在重试时可能产生重复情景记忆片段。
    2. `tests/test_llm_utils.py` 校验 `_store_episodic(user_id, conv_id, text, summary)` 的调用及摘要参数。`tests/test_chat_reliability.py::test_concurrent_compression_commits_only_one_snapshot` 校验两个压缩任务竞争时只有获胜快照触发首次归档。
  - **规范**：保留首次归档与成功提交的快照之间的关联。现有写入使用基于 `{user_id}:{conv_id}:{sha256(text)[:16]}` 的确定性 `doc_id`，优先使用 `upsert`。
- **归档失败恢复（已修复）**：Redis 已裁剪、Chroma 写入失败时，单靠确定性文档 ID 无法重建归档输入。摘要、裁剪和待归档入队现在同属一个 Redis 事务。Chroma upsert 成功后才确认待办。写失败或确认前中断时，同一会话下次后台维护会按提交顺序补写，无需重新生成摘要。待办不随工作记忆的 24 小时 TTL 过期；会话没有再次维护时，待办会继续保留。回归入口为 `tests/test_chat_reliability.py` 的情景归档、并发压缩和新增消息保留用例。

## 并行编排

涉及目录或文件 `backend/agents/agent_orchestrator.py`。

- **同一工单包含多个错误码与账单请求**。此前技术分支检索到 401 资料后，合并答复会漏掉同一工单里的 403，并返回已完成。现在逐个错误码选择排障资料，共用同一资料时只引用一次；缺少命中时使用本地错误码说明，仍无法识别时请求补充并标记部分完成。账单结论继续来自该订单流水。回归见 `tests/test_chat_reliability.py::test_cross_domain_chat_preserves_verified_ledger`。

- **排障资料同时写了用户未问的错误码（已修复）**。查账加排障时，命中兼有 401、403 和 500 的文档曾引用整段，造成答复包含无关步骤。现在按错误码分段，保留相关段落里未重复写错误码的后续步骤。只有标题、或多种错误混写而无法分离时，使用本地错误码说明。回归见 `tests/test_chat_reliability.py::test_composite_diagnostics_cite_only_requested_code`。

- **排障步骤写在 Markdown 子标题下（已修复）**。在旧切块里，通用子标题曾切断父标题的错误码范围。Markdown 切块里的章节路径还可能被误当作正文，导致只有标题的片段先占用该错误码。现在子标题继承父级错误码，章节路径用于定位，正文用于判断证据是否足够。回归覆盖两种切块格式，见 `tests/test_chat_reliability.py::test_composite_diagnostics_respects_markdown_sections`。

- **通用问题与流水同轮请求（已修复）**。同时问积分和核对流水时，账单答复曾覆盖通用答案，并附上无关的排障提示。通用分支现在只接收可独立识别的通用问题，流水仍由工具结果渲染，排障段仅在需要排障时生成。回归见 `tests/test_chat_reliability.py::test_general_and_billing_chat_keep_independent_answer`。

- **登录故障未给出新错误码（已修复）**。检索排名靠前的积分资料曾直接进入登录排障答复。现在只引用与登录或认证相关的步骤。缺少适用资料时，保留已核实流水，请用户补充信息，并将该轮标为部分完成。回归见 `tests/test_chat_reliability.py::test_composite_diagnostics_ignores_closed_incident_before_new_issue`。

- **只启用通用 Agent 时的排障与查账**。通用 Agent 可以同时取到故障操作卡和订单流水。过去合并答复时根据可用的专业 Agent 判断是否引用排障资料，导致用户只看到流水。现在按本轮诉求引用已有技术证据，用户明确拒绝排障时，即使提到 HTTP 错误码，也只返回账单。回归见 `tests/test_chat_reliability.py::test_general_agent_ledger_preserves_requested_diagnostics`。

- **`run_parallel` 共享可变 `Request` 导致并发状态污染**：
  - **坑点**：`Request` dataclass 中的 `tool_attempts: List` 和 `unsafe_tool_calls: set` 是可变引用。若 `run_parallel` 直接将同一个 `req` 传给多个并发协程 `[self._execute(req, at) for at in agent_types]`，各分支会并发读写同一个列表与集合。
  - **当前实现**：每个分支独立记录工具轨迹和账单结果。副作用工具的占用集合在同一轮内共享，在第一次等待前登记，避免两个分支同时执行同一写操作。详见 `tests/test_chat_reliability.py::test_parallel_branches_reserve_same_write_once`。
- **`AgentStats.routing_score` 在线表现迟钝**：
  - **坑点**：若只用累计 `self.success_rate` 和 `self.avg_ms`，历史请求基数大时近期连续超时/失败无法及时反映到同池实例选择上。
  - **规范**：`routing_score()` 应结合 `self.recent()`（5 分钟滑窗），当滑窗存在样本时按滑窗与累计加权计算（`recent_n >= 3` 时滑窗权重 0.7）。

## 知识检索与评测

涉及目录或文件 `backend/tooling/` & `backend/evaluation/`。

- **删除最后一篇文档后的空搜索**。两个 API 进程共用 Redis 和 Chroma 时，发布、更新、删除均已生效，工作台却把最后一次搜索显示为「检索失败」。所有子查询正常返回空列表时，现在显示「暂未找到相关知识」。若没有任何命中且有子查询执行失败，返回失败，避免将存储故障缓存为空结果。回归见 `tests/test_knowledge_publications.py::test_deleting_last_document_returns_successful_empty_search` 和 `tests/test_tool_manager.py::test_failed_recall_cannot_certify_an_empty_result`。

- **同内容重建与详情读取（已修复）**：删除确认绑定独立发布批次，证据继续按内容摘要引用。详情在读片段期间遇到同一文档发布变化时重读。回归见 `tests/test_knowledge_documents.py` 和 `tests/test_knowledge_publications.py`。
- **四维评测登记和执行权回包丢失（已修复）**。Redis 先登记摘要，进程实际运行前竞争一次性执行权。首次 POST 回包丢失可用原操作编号补接。执行权回包和后续读取都失联时，任务留在原进程队列重试确认。查询明确提示尚未开始时，工作台再次运行会用原操作编号提交。回归见 `tests/test_eval_jobs.py` 和 `frontend/tests/pythonApi.test.js`。
- **四维评测换进程查询（已修复）**。此前执行权在 Redis、报告在执行进程内存，重启就查不到已完成的报告。现在取得执行权和登记运行状态在 Redis 中原子完成。每 10 秒上报进度，终态报告与执行权登记一起保留至到期。若 Redis 短暂断开，原进程只补写报告。心跳超过 30 秒且缺少终态时，查询返回任务编号和「结果未知」，再次提交原编号不会重复执行；开始新任务前需核对可能已经产生的费用。回归见 `tests/test_eval_jobs.py` 的跨进程读取、终态写入丢包用例和 `frontend/tests/pythonApi.test.js` 的失联提醒用例。
- **发布超时后迟到提交（已修复）**：Chroma 发布请求超时，或 Redis 写锁失效且 Chroma 未确认撤销时，原发布仍可能提交。发布序号结果未知时保持缓存停用，确认该序号的发布记录后才恢复。回归见 `tests/test_knowledge_publications.py`。
- **文档更新中断（已修复）**：缩短同名资料时，原地覆盖首片再删除旧尾片会在清理失败后留下混版。当前实现先暂存整版，再追加独立 Chroma 发布记录，最后清理旧片段。词面和向量读取核对发布版本；跨发布的查询改写结果以原查询重新读取。回归入口为 `tests/test_lexical_index.py` 和 `tests/test_tool_manager.py`。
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
  - Windows 上的 `asyncio` 需要通过本地 `socket.socketpair` 唤醒事件循环。CPython 3.12.3 的 Python 实现名为 `socketpair`，3.12.10 的同一入口指向 `_fallback_socketpair`。检索与回答评测的子进程审计曾因匹配旧函数名而误报联网。两项回归现在核对直接调用者是否为标准库入口的代码对象，并只允许其连接回环地址。业务代码发起的连接仍会被拦截。
- **扩池实验的可比性**：先核对冻结哈希、正例证据组和强负例的产品或套餐适用范围。A/B 在同池、同 split、同预算下配对，跨池结果按各自的配对报告查看。真实 ONNX 和 synthetic 分开记录。扩池实测中 B 在 dev 多找回两题，validation 主指标持平。最终 Top-K 漏证据时，先检查融合前候选的片段 ID，再判断该改召回还是重排。复现入口见 `backend/README.md` 的「本地检索记录」。
- **词面耗时与候选截断要同时测**：在合成扩池的 HTTP 实测中，词面候选获取成为主要耗时。取消 200 条上限后，原谓词可找回被截断的证据组；同候选按 ID 读取的对照只用于估计候选查找的优化空间。索引接入前需验证固定预算下的召回和增删改后的跨进程一致性。复现入口与原始数据见 `backend/data/eval/lexical-benchmark-20261118/`。

## 账单沙盒
- **账单读取失败与换单（已修复）**。查无记录或 SQLite 读取失败时按工具结果生成说明。旧合并逻辑逐句过滤金额和账单词，技术分支的“第二笔已结算”仍会混入答复。现在跨域查账按分支引用检索原文或内置错误码步骤，流水段直接读取本轮目标订单的工具结果。账单分支中断时也报告未核实。换单时排除描述旧单的语句，即使它出现在换单指令后。目标不明确时保存等待新单号的状态，后续核验追问继续补问。回归见 `tests/test_chat_reliability.py`。
- **单域流水事实（已修复）**：自然语言查账成功后，单域路径曾直接显示与 SQLite 流水相反的模型总结。单域和跨域共用确定性流水渲染。回归用例 `tests/test_chat_reliability.py::test_single_domain_chat_preserves_verified_ledger` 同时核对金额、已入账、预授权及回执重放。

- **工具可用与实际调用要分别验收**：真实模型曾把合法的 `ORD-20261024` 判断为格式不符，只查了知识库。工具契约和账单 Skill 明确 `ORD-` 加 8 位数字的格式后，同一句话复验通过。验收要看 `query_sandbox_order_ledger` 的工具名、订单参数、成功状态及最终金额解释，覆盖「已入账」和「预授权冻结」。
- **工具成功与合并回复要分别验收**。并行技术与账单请求中，曾出现账单工具成功但合并回复漏掉两笔流水事实。回归覆盖成功、查无记录、SQLite 异常和账单分支中断，分别检查最终答复、技术建议来源以及回执重放。
- **业务写入与聊天回执各自有幂等边界**：Redis 回执可处理同一聊天请求重放。换会话或请求 ID，仍由 SQLite 的订单唯一约束保证同一核验申请返回原单号。回归覆盖 SQLite 提交后 Redis 回执失败、并发确认和按单号查询，并直接核对数据库行数。测试用例在 `backend/tests/test_chat_reliability.py`。

## 聊天断流与重试
- **多标签页与历史范围（已修复）**。当前会话保存在各自标签页，刷新能够找回自己的待恢复请求。取回回执时用请求编号先与已显示消息合并，再读取近期历史。这样历史读取失败也只显示一份，原答复超出近期窗口后仍能在当前页面显示。回归见 `frontend/tests/pythonApi.test.js` 和 `frontend/tests/requestState.test.js`。
- **跨来源连接设置（已修复）**：直接保存新域名时，自动健康检查曾携带弹窗预填的旧令牌。按协议、域名和端口判断来源，切换来源时清除旧令牌。回归见 `frontend/tests/requestState.test.js`。

- **阶段埋点和聊天事务保持独立**：`/chat` 与 `/chat/stream` 共用 `_run_chat()`。阶段事件取自实际执行点，`final` 在会话与回执提交后发出。一次全量回归发现单路埋点提前读取并行路由的 `agent_types`，破坏了原先只提供 `primary_agent` 的测试替身。单路从 `primary_agent` 取值，并行分支使用实际路由列表。
- **连接结束与事务完成分开验证**：断流后原轮次在既有租约和超时内继续收尾。同一消息、会话和 `client_request_id` 重试应取回原回执。测试至少覆盖 SQLite 已写、Redis 尚未提交时断开，并核对只有一条核验记录和一问一答。工作台还应验证重试保留请求 ID、替换失败提示、切换会话后旧阶段无法覆盖新界面。
- **区分 HTTP 失败与流内失败**：鉴权和参数错误用 HTTP 状态返回，开流后的处理错误走 `error` 事件。工作台仅在流接口返回 HTTP 404/405 时回退旧路由。流内错误或提前结束按原请求语义处理。解析测试覆盖跨网络分片的 UTF-8 与事件边界。检查是否实时抵达时，用实际 HTTP 流记录阶段和 `final` 的到达时刻，再看工作台显示。

## 本地验收与分批提交

- **上游换 IP 后网关要自动恢复（已修复）**：只重建后端时，曾出现后端健康为 200、网关持续 404。Compose 的各个 Nginx 入口通过 Docker DNS 动态解析上游。回归入口为 `backend/tests/verify_gateway_recovery.py`，同时检查查询参数、新旧 API 前缀与网关启动时间。Prometheus 验收应检查应用 target 为 `up`，Compose 令牌路径以 `SERVICEPILOT_METRICS_TOKEN_PATH` 为先，旧名作后备。

- **本地依赖用独立实例**：Docker Desktop 显示运行与 Linux 引擎就绪是两件事，使用 `docker info` 和服务 `/health` 确认。真实验收使用独立 Redis、Chroma、SQLite 路径及回环端口。验收后只停止本次启动的实例。采用真实模型时先核对当前授权，运行证据保留请求 ID、阶段、必要工具返回和数据库断言。
- **共用文件按批次拆分时验证暂存区**：账单与 SSE 同时修改 `api/main.py` 和可靠性测试，整文件暂存会提前带入后一批的依赖。查看 `git diff --cached`，必要时把暂存区导出到独立目录跑该批测试。批准推送后再核对远端分支提交与本地 HEAD。
