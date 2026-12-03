"""Local demonstration of the shipped workbench and the real chat/review API."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import fakeredis.aioredis
from prometheus_client import CollectorRegistry
from starlette.responses import HTMLResponse
from starlette.middleware.exceptions import ExceptionMiddleware
from starlette.staticfiles import StaticFiles
import uvicorn

DEMO = Path(__file__).resolve().parent
ROOT = DEMO.parents[1]
sys.path.insert(0, str(ROOT / "backend"))
with patch("dotenv.load_dotenv", return_value=False), patch("dotenv.main.DotEnv.dict", return_value={}):
    from api import main
    from agents.agent_orchestrator import AgentOrchestrator
    from agents.sandbox_tools import ORDER_LOOKUP
    from core.concurrency import KeyedLocks
    from core.intent_recognizer import IntentCategory, IntentRecognizer, IntentResult, UrgencyLevel
    from core.skill_loader import SkillManager
    from memory.conversation_memory import MemoryManager
    from monitor.performance_monitor import PerformanceMonitor
    from tooling.sandbox_store import DEMO_ORDER_ID, DEMO_USER_ID, SandboxStore


class FixtureIntent(IntentRecognizer):
    def __init__(self):
        pass

    async def recognize(self, message, history=None):
        return IntentResult(IntentCategory.REFUND, .95, UrgencyLevel.LOW, "billing",
                            self._extract_entities(message), "demo-fixture", 0)


class FixedKnowledge:
    """A single public fixture passage for the 401 lookup; no Chroma process."""
    passage = {"title": "身份认证排障", "content": "登录返回 401 时，核对 Token 有效期、认证方式及请求环境。"}

    def __init__(self):
        self._tools = {"knowledge_search": SimpleNamespace(handler=self.call)}

    async def check_health(self):
        return True

    async def doc_count_async(self):
        return 1

    async def call(self, name, arguments):
        return SimpleNamespace(success=True, data=[self.passage], cached=False, reranked=False)

    async def search_with_rewrite(self, name, query, top_k):
        return await self.call(name, {"query": query, "top_k": top_k})

    def get_stats(self):
        return {}


async def fixed_model(**kwargs):
    names = {tool["name"] for tool in kwargs.get("tools", [])}
    history = kwargs["messages"]
    tool_result = isinstance(history[-1]["content"], list)
    if not tool_result and ORDER_LOOKUP in names:
        block = {"type": "tool_use", "id": "demo-ledger", "name": ORDER_LOOKUP, "input": {"order_id": DEMO_ORDER_ID}}
    elif not tool_result and "lookup_error_code" in names:
        block = {"type": "tool_use", "id": "demo-knowledge", "name": "search_knowledge_base", "input": {"query": "登录 401 如何排查"}}
    elif ORDER_LOOKUP in names:
        block = {"type": "text", "text": "账单流水已核对，请分别查看入账记录与授权冻结。"}
    else:
        block = {"type": "text", "text": "登录 401 · 请核对 Token 是否过期、认证方式与当前请求环境，再重新登录。"}
    return SimpleNamespace(content=[block], stop_reason="tool_use" if block["type"] == "tool_use" else "end_turn")


def make_app(workdir):
    dist = ROOT / "frontend/dist"
    if not (dist / "index.html").is_file():
        raise SystemExit("请先在 frontend/ 运行 npm ci 和 npm run build。")
    assets = ExceptionMiddleware(StaticFiles(directory=dist))
    banner = ('<aside style="position:fixed;z-index:99;top:0;left:50%;transform:translateX(-50%);'
              'background:#203b33;color:white;padding:4px 14px;border-radius:0 0 6px 6px;'
              'font:12px/1.5 sans-serif;white-space:nowrap">本机演示 · 固定模型与检索 · SQLite / FakeRedis</aside>')
    index = (dist / "index.html").read_text(encoding="utf-8").replace("</body>", banner + "</body>")

    @asynccontextmanager
    async def lifespan(_):
        store = SandboxStore(workdir / "ledger.sqlite3")
        store.initialize()
        memory = MemoryManager.__new__(MemoryManager)
        memory._redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        memory._request_locks = KeyedLocks()
        memory._search_episodic = AsyncMock(return_value=[])
        memory._get_profile = AsyncMock(return_value={})
        memory._health_probe = memory._profile_health_probe = SimpleNamespace(check=AsyncMock(return_value=True))
        knowledge = FixedKnowledge()
        skills = SkillManager(ROOT / "backend/skills")
        skills.reload()
        orchestrator = AgentOrchestrator("unused", model="demo-fixture", intent_recognizer=FixtureIntent(),
                                        client=SimpleNamespace(messages=SimpleNamespace(create=fixed_model)), skill_manager=skills)
        main._memory, main._sandbox_store = memory, store
        main._orchestrator, main._tool_manager, main._skill_manager = orchestrator, knowledge, skills
        main._monitor = PerformanceMonitor(orchestrator, knowledge, registry=CollectorRegistry())
        main._refresh_agent_tools()
        try:
            yield
        finally:
            if main._stream_turns:
                await asyncio.gather(*main._stream_turns, return_exceptions=True)
            await memory._redis.aclose()

    main.app.router.lifespan_context = lifespan
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            return await main.app(scope, receive, send)
        path = scope["path"]
        if path.startswith("/api/servicepilot/"):
            path = path.removeprefix("/api/servicepilot")
            return await main.app({**scope, "path": path, "raw_path": path.encode()}, receive, send)
        if path == "/":
            return await HTMLResponse(index)(scope, receive, send)
        return await assets(scope, receive, send)
    return app


async def run(args):
    customer, admin = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    os.environ["SERVICEPILOT_API_TOKENS"] = json.dumps({
        customer: {"user_id": DEMO_USER_ID, "role": "user"}, admin: {"user_id": "demo-reviewer", "role": "admin"}})
    os.environ["SERVICEPILOT_ENV"] = "development"
    with TemporaryDirectory(prefix="servicepilot-demo-") as temp, socket.socket() as sock:
        sock.bind(("127.0.0.1", args.port))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(make_app(Path(temp)), log_level="warning", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started and not task.done():
                await asyncio.sleep(.05)
            if not server.started:
                raise RuntimeError("演示服务启动失败")
            if args.record:
                env = dict(os.environ, DEMO_URL=url, DEMO_CUSTOMER=customer, DEMO_ADMIN=admin)
                proc = await asyncio.create_subprocess_exec("node", str(DEMO / "record.cjs"), env=env)
                if await proc.wait():
                    raise RuntimeError("录制或断言失败")
            else:
                print(f"本机工作台 {url}\n客户 u1001 的临时 Token: {customer}\n管理员的临时 Token: {admin}", flush=True)
                await task
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--record", action="store_true")
    asyncio.run(run(parser.parse_args()))
