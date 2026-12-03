# ServicePilot 项目协作指南

ServicePilot 是带工具调用、会话记忆与离线评测的企业客服助手。后端在 `backend/`，Vue 工作台在 `frontend/`。

## 启动与任务入口

- 动手前看本次任务说明、[根 README](README.md) 和 `git status`。启动按根 README 的「快速开始」。统一启动和 [前端独立启动](frontend/README.md#docker) 的端口重叠，选择一种。
- 修改聊天、账单、知识库或评测时，先看 [后端 README](backend/README.md)。修改工作台或网关连接时，先看 [前端 README](frontend/README.md)。
- 已知问题的触发条件、原因和回归用例见 [工程避坑记录](docs/ENGINEERING_NOTES.md)。按下面的入口查阅。

| 改动涉及 | 对应记录 |
| --- | --- |
| 意图识别、会话记忆、多 Agent 协作 | [意图识别](docs/ENGINEERING_NOTES.md#意图识别)、[会话记忆](docs/ENGINEERING_NOTES.md#会话记忆)、[并行编排](docs/ENGINEERING_NOTES.md#并行编排) |
| 知识库、检索或评测 | [知识检索与评测](docs/ENGINEERING_NOTES.md#知识检索与评测) |
| 账单核验、聊天流式响应或工作台恢复 | [账单沙盒](docs/ENGINEERING_NOTES.md#账单沙盒)、[聊天断流与重试](docs/ENGINEERING_NOTES.md#聊天断流与重试) |
| 网关、真实环境试验或分批提交 | [本地验收与分批提交](docs/ENGINEERING_NOTES.md#本地验收与分批提交) |

## 必须保住的行为和操作边界

- 改接口、配置或工具资源时，保留 `SERVICEPILOT_*` 与 `ZHIYING_*` 环境变量、`/api/servicepilot` 与 `/api/zhiying` 网关前缀、`servicepilot://` 与 `zhiying://` 资源标识，以及 `window.__SERVICEPILOT_CONFIG__` 前端配置入口。保持鉴权与失败时的行为兼容。
- 改聊天重试或账单核验时，同一请求重试要能取回原结果，同一笔核验只生成一张核验单。运行 [聊天可靠性测试](backend/tests/test_chat_reliability.py)，检查回执和数据库记录。
- 改工作台断线或恢复提示时，向用户说明下一步操作。核对重试沿用原请求编号、刷新后可以恢复、切换会话后旧结果不会覆盖新界面。对照 [会话与失败边界](frontend/README.md#会话与失败边界) 和 [工作台状态测试](frontend/tests/requestState.test.js)。
- 在当前仓库和用户批准的范围内修改，保留工作区已有改动。不要执行 `git reset --hard`，不要操作相邻旧项目、旧数据库或旧 Docker 卷。提交、推送和线上部署需要用户明确要求。
- 文档跟踪范围以 `.gitignore` 为准。运行报告放 `backend/data/eval/`，真实环境配置与数据库文件留在本地。排查本机代理或长压测问题时，可查看本地 `AGENTS.local.md`（如有）。

## 开发与验证

- 后端使用 Python 3.12。在 `backend/` 下用项目虚拟环境运行 PowerShell 命令。首次准备测试环境时先装开发依赖。

  ```powershell
  .\.venv\Scripts\python.exe -X utf8 -m pip install -r requirements-dev.txt
  .\.venv\Scripts\python.exe -X utf8 -m pytest tests -q
  ```

- 前端使用 Node.js 22。在 `frontend/` 首次安装依赖用 `npm ci`，验证用 `npm test` 和 `npm run build`。完整检查入口见 [持续集成配置](.github/workflows/ci.yml)。
- 先跑受影响的测试。修改后端共享接口、鉴权或新旧协议兼容逻辑时，运行后端全量离线测试。协议变化影响工作台时，加跑前端测试和构建。分别报告通过、失败和未验证项；遇到阻塞时先完成其余独立检查，再说明原因。
- 单元测试使用固定样例和模拟依赖，不读取真实 `.env`，不访问公网。[测试配置](backend/tests/conftest.py) 会拦截 dotenv 加载。真实模型试验单独验收，调用收费模型前确认授权，不读取真实 `.env` 中的密钥。离线模拟与在线实测分开汇报，召回率、延迟和 Token 消耗只报告实际测量的数据。
- 可复现、可能再次影响项目的问题，在 [工程避坑记录](docs/ENGINEERING_NOTES.md) 更新现有同类条目或补记。
