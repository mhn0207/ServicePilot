# ServicePilot｜带工具调用与评测的企业客服 Agent

[![CI](https://github.com/mhn0207/ServicePilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mhn0207/ServicePilot/actions/workflows/ci.yml?query=branch%3Amain)

ServicePilot 用 FastAPI、Vue、Redis 和 ChromaDB 处理企业客服的技术排障与账单核验。技术与账单 Agent 可以并行处理同一条消息，客户可提交核验申请，审核员查看流水后作出决定，客户再查到结论。

## 三分钟体验

| 想看什么 | 入口 |
| --- | --- |
| 一条 401 和疑似重复扣款请求怎样分流，断流后怎样找回原答复 | [约 38 秒工作台录屏](docs/demo/servicepilot.webm) · [无模型 Key 的本地演示](docs/demo/README.md) |
| 单 Agent 和路由方案各在哪些问题上出错？关键词答对后，还有哪些业务断言缺依据？ | [22 例留出对照、5 例新题的全部匿名复核与离线复算](docs/evaluation/README.md) |
| 订单核验怎样避免重复写入，知识库增长怎样影响耗时 | [人工核验操作步骤](backend/README.md#账单沙盒演示) · [压测摘要与复跑命令](docs/benchmarks/README.md) |
| 核验单提交后断线，刷新会发生什么？ | [Chrome 断线与恢复验收](docs/benchmarks/README.md#浏览器提交核验后断线再刷新) |

点工作台的「支付争议」会带上演示订单号 `ORD-20261024`。可以跟随请求编号查看分流、查证、重试和人工决定。省略订单号时，客户会收到补充单号的提示。演示使用固定模型响应和合成订单，真实模型对新问题的表现见中文评测。[项目来源](#演进说明-project-evolution)

[![工作台中，两笔 199 元流水分别标为已入账和预授权冻结，右侧可见技术与账单分支](docs/demo/workbench.png)](docs/demo/servicepilot.webm)

## 跟随一条客服请求

> 登录时报 401，同时订单 ORD-20261024 疑似重复扣款，请分别说明如何处理。

1. **技术分支**在知识库检索 401 证据，给出检查 Token 有效期、认证方式和请求环境的步骤。
2. **账单分支**查 SQLite 沙盒订单。答复保留两条核实结果，`CHG-DEMO-01` 的 **199 元已入账**，`CHG-DEMO-02` 的 **199 元预授权冻结（未入账）**。
3. **重发请求**时保留同一会话、消息和 `client_request_id`。接口返回原回执，会话历史仍只有一问一答。
4. **提交人工核验**后，审核员通过独立身份读取流水、登记通过或驳回及原因。客户用核验单号或在原会话追问进度，可得到最新结论。沙盒只记录核验决定。

[复跑这条案例](backend/README.md#最短真实验收) · [体验工作台账单沙盒](backend/README.md#账单沙盒演示)

## 评测结果

| 工程问题 | 可复查的观察 |
| --- | --- |
| 多角色是否更适合新工单？ | 12 月 2 日的真实模型对照包含 22 个新编场景，每组 24 轮。单 Agent／路由的自动通过轮次为 **16/24、9/24**，工具命中为 **18/26、10/26**。路由中位耗时较短。[逐题证据与离线复算](docs/evaluation/README.md) |
| 查到工具、命中事实，答复就可靠吗？ | 12 月 3 日另冻 5 例、每组 6 轮。`deepseek-flash` 实测中两组工具断言都命中 6/6，自动通过轮次为 **5/6、6/6**。对全部 12 份答复做独立 AI 盲读后，按整例是单 Agent 独自通过 2 例、路由独自通过 1 例、双方失败 2 例。可逐份查看未获操作卡支持的审批和报修要求。[原文与盲读结果](docs/evaluation/README.md#2026-12-03-五例实测与全量盲读) |
| 修复前的路由基线怎么样？ | 12 月 3 日用真实 API 补测 12 道合成工单，**10/12** 的 Agent 角色集合符合预期。两道只问账单的题引用了已解决的错误码，当时被加派技术 Agent。[修复前逐题结果](docs/benchmarks/interview-20261203/routing.json) |
| 重发会产生几次提交？ | 本机双实例对同一沙盒订单并发提交 **64 次，最终生成 1 张核验单**。另以 4 类工单短压真实模型，各档共 72/72 轮成功，8 并发的 P95 为 4.83 秒。[并发摘要与边界](docs/benchmarks/README.md#实习项目本机复测--2026-12-03--52dc834) |
| 倒排索引在哪些条件下值得用？ | 本机 5,000 片合成池、4 并发下，前三条证据的平均覆盖率从 71.74% 升至 97.83%，P95 从 2.451 秒降至 0.958 秒。120 和 1,000 片时 P95 上升。[三档规模与运行条件](docs/benchmarks/README.md#实习项目本机复测--2026-12-03--52dc834) |

固定替身可以重现丢回执、工具失败等工程边界。检索、重排、回答质量和工具编排的样本、分母、模型与运行日期见[后端实验明细](backend/README.md#数据与已有实验结论)。

## 工程实现

- **会话与工具可靠性**。Redis 会话租约、原子提交与请求回执，配合 SQLite 订单唯一约束保护账单核验副作用。工具熔断、恢复探测和请求预算控制故障与超时。
- **可追溯检索**。Chroma 向量和词面 BM25 混合排序，知识片段按内容版本定位。知识变更后，Redis 共享版本使其他 API 进程识别旧缓存。
- **分层评测**。证据召回、检索策略消融、实际证据与标准证据的回答对照，以及 Agent 工具与多轮状态验收。

[后端架构与接口](backend/README.md#请求链路) · [评测入口](backend/README.md#评测入口)

## 快速开始

需要安装 Docker / Docker Compose，并准备兼容 Anthropic Messages API（支持 Tool Calling）的模型服务凭据。在仓库根目录打开 PowerShell：

```powershell
if (!(Test-Path backend/.env)) { Copy-Item backend/.env.example backend/.env }
# 编辑 backend/.env，填入 ANTHROPIC_API_KEY、ANTHROPIC_MODEL 与 ANTHROPIC_BASE_URL
Set-Location backend

docker compose -p servicepilot-local -f docker-compose.yml -f docker-compose.web.yml up -d --build --wait --wait-timeout 180
```

| 服务入口 | 默认地址 | 说明 |
| --- | --- | --- |
| **Web 工作台** | http://localhost:5174 | 聊天、知识文档管理、工具轨迹审查、RAG 离线验收 |
| **统一网关** | http://localhost | Nginx 提供工作台与 `/api/servicepilot/`，兼容 `/api/zhiying/` |
| **Swagger API 文档** | http://localhost:8000/docs | FastAPI OpenAPI 交互式文档 |
| **存储就绪探针** | http://localhost:8000/health | 2 秒预算内并发探测 Redis 与 ChromaDB 集合状态 |
| **Prometheus** | http://localhost:9090 | 指标采集与监控面板 |

- **本地演示**。示例配置启用 `SERVICEPILOT_ENV=development`，空库会导入演示政策，外部 MCP 默认关闭。复合订单案例另需[启用账单沙盒](backend/README.md#账单沙盒演示)。
- **日常启停**。沿用上面的项目名和两个 Compose 文件，执行 `stop` 或 `restart` 时去掉 `up` 专用选项，即可保留本地数据卷。开启 API 鉴权后，按[采集配置](backend/README.md#prometheus-采集身份)设置独立指标令牌。

---

## 本地开发与自动化测试

Windows 原生安装完整后端时，Python 3.12 需要用 C++ 编译器构建 Chroma 的依赖。先安装 Visual Studio Build Tools 的「使用 C++ 的桌面开发」工作负载，再按后端说明创建独立环境并运行全量测试。只想体验工作台可以使用仅需预编译包的离线演示。[Windows 安装与全量测试](backend/README.md#离线测试) · [离线演示](docs/demo/README.md)

```bash
# 1. 后端测试（在 backend/ 目录下使用 Python 3.12 虚拟环境）
python -X utf8 -m pip install -r requirements-dev.txt
python -X utf8 -m pytest tests -q

# 2. 前端测试与构建（在 frontend/ 目录下，Node 22）
npm ci
npm test
npm run build
```

以上命令在 PowerShell、macOS 和 Linux 下相同。推送到 `main`、展示分支及每个 Pull Request 会由 GitHub Actions 执行同一组检查（`.github/workflows/ci.yml`）；测试不读取 `.env`，不需要模型 Key。配置及验证范围见 [后端说明](backend/README.md)，前端开发见 [工作台说明](frontend/README.md)。

---

## 目录结构

```text
backend/
  agents/                多 Agent 编排器、角色契约与领域工具定义
  api/                   FastAPI 路由、鉴权中间件与生命周期管理
  core/                  三路意图识别、多轮会话状态、分布式锁与请求阶段预算
  memory/                Redis 工作记忆与 ChromaDB 情景记忆/用户画像管理
  tooling/               混合检索知识库、文档版本维护、MCP Client/Server
  evaluation/            四层评测协议、源码溯源打包、冻结语料与离线 Fixture
  scripts/               检索证据、策略消融、回答质量与 Agent 评测 CLI
  skills/                可热加载的领域业务规则 (Markdown Skills)
  tests/                 后端单元、集成与回归测试套件
frontend/
  src/                   Vue 3 工作台、请求代次状态机与 API 客户端适配
  tests/                 前端接口契约、会话恢复与并发状态隔离测试
```

> **兼容性说明**：系统全面支持 `SERVICEPILOT_*` 环境变量、`/api/servicepilot` 网关前缀与 `servicepilot://` MCP 资源标识，同时向下兼容历史 `ZHIYING_*` 与 `/api/zhiying` 协议标识。

---

## 演进说明 (Project Evolution)

**起点。** ServicePilot 的应用基线 `3151150` 由两个已有工作区整理而来。基线已含多角色编排、意图识别、工具管理、会话锁和重复请求回执。整理者记录的后端来源是 `Biscuit-AI531/EchoMind`，当时还有未提交改动。2026-12-03 匿名访问该后端仓库返回 404，本仓库也无法解析记录中的旧提交 `b1adff4`。后端逐文件归属仍需原仓库历史佐证。[基线已有能力](https://github.com/mhn0207/ServicePilot/blob/31511506bfe1d3714807c569bcd2fec140d9ce0a/README.md#L7-L15) · [整理时的来源记录](https://github.com/mhn0207/ServicePilot/blob/31511506bfe1d3714807c569bcd2fec140d9ce0a/README.md#L129-L133)

**工作台来源。** 公开的 EchoMindFrontend 快照与 ServicePilot 基线有六个同路径文件的 Git 内容对象编号完全一致，包含请求详情组件、图标组件和评测轮询模块。例如 `RequestInspector.vue` 两边的内容编号均为 `0ce70937fcf081f3d28a0b1c7f3fff4bdc758625`。下表列出基线之后可按提交核对的改造。[EchoMindFrontend 原文件](https://github.com/Biscuit-AI531/EchoMindFrontend/blob/2ec9d14ed094203d455ceae311ebb5fc52911674/src/components/RequestInspector.vue) · [ServicePilot 基线文件](https://github.com/mhn0207/ServicePilot/blob/31511506bfe1d3714807c569bcd2fec140d9ce0a/frontend/src/components/RequestInspector.vue)

| 可追踪的改造 | 提交依据 |
| --- | --- |
| mhn 在已有回执上接入流式进度和工作台断流重试，并在 SQLite 中按订单去重核验申请 | [流式入口与重试](https://github.com/mhn0207/ServicePilot/commit/a880a23) · [账单沙盒](https://github.com/mhn0207/ServicePilot/commit/eb5c271) |
| mhn 维护的知识版本缓存、词面倒排索引和分层评测 | [共享缓存](https://github.com/mhn0207/ServicePilot/commit/6af0c4a) · [检索索引](https://github.com/mhn0207/ServicePilot/commit/0551342) · [离线编排评测](https://github.com/mhn0207/ServicePilot/commit/98dd132) |
| 以 Lsy04-c 署名提交的协作改动 | [中文业务语料](https://github.com/mhn0207/ServicePilot/commit/8c1ce42) · [执行预算与提示词缓存](https://github.com/mhn0207/ServicePilot/commit/abc6152) · [持续集成与哈希校验](https://github.com/mhn0207/ServicePilot/commit/89ca1e8) |

展示分支进一步整合了人工复核、按发布记录读取知识、中文成对评测和故障恢复。这一轮修复、回归与演示整理使用了 Codex 辅助。核验单记录审核决定，示例订单与流水均为合成数据。[展示分支集成提交](https://github.com/mhn0207/ServicePilot/commit/a556007)

**许可证来源。** 另一条仓库历史的初始化提交 `071f789` 只添加了一份 MIT 文件。两条历史合并后，维护者因上游授权未经确认，在 `dd89e96` 撤下了该文件。上游代码的许可范围仍需权利人的许可文本或授权记录确认。[初始文件](https://github.com/mhn0207/ServicePilot/commit/071f789) · [合并记录](https://github.com/mhn0207/ServicePilot/commit/3fa89cc) · [撤下说明](https://github.com/mhn0207/ServicePilot/commit/dd89e96)
