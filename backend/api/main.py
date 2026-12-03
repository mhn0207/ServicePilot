"""
ServicePilot 企业服务咨询系统 — FastAPI 入口

启动时打印图案。
所有核心组件在 lifespan 中初始化，通过环境变量配置。
"""
import asyncio
import json
import logging
import os
import pathlib
import sqlite3
import sys
import time
import uuid
from contextlib import asynccontextmanager
from contextlib import nullcontext
from typing import Any, Dict, List, Literal, Optional


_ROOT = str(pathlib.Path(__file__).parent.parent.resolve())
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Response, UploadFile, File, Query, Path as ApiPath, Request as HTTPRequest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, model_validator
from redis.exceptions import RedisError
from agents.sandbox_tools import (
    COMMANDS, asks_review_status, build_sandbox_tools, is_review_followup, review_lookup_target,
    run_sandbox_command,
)
from api.refund_reviews import refund_review_router
from core.chat_progress import collect_chat_progress, emit_chat_stage
from core.conversation_state import merge_state
from core.env import env_bool, env_value, is_production
from core.performance import collect_performance, measure_stage, performance_snapshot
from core.request_budget import POLICY, chat_budget
from core.concurrency import ConversationBusyError, LeaseLostError
from core.knowledge_revision import KnowledgeRevision, PublicationUnconfirmed
from core.order_entities import switched_order_ids
from tooling.knowledge_chunks import MARKDOWN_CHUNKING, ChunkStrategy
from tooling.sandbox_store import SandboxStore

load_dotenv(pathlib.Path(_ROOT) / '.env')

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO")),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BANNER = r"""
   ╔══════════════════════╗
   ║   ServicePilot       ║
   ║  企业服务咨询系统       ║
   ╚══════════════════════╝
"""

# ── 全局组件（lifespan 中初始化）─────────────────────────────────────────────
_orchestrator = None
_memory       = None
_tool_manager = None
_monitor      = None
_evaluator    = None
_eval_orchestrator = None
_eval_tool_manager = None
_skill_manager = None
_profile_updater = None
_mcp_client = None
_sandbox_store: SandboxStore | None = None
_knowledge_revision: KnowledgeRevision | None = None
_stream_turns: set[asyncio.Task] = set()
from evaluation.jobs import EvaluationJobs, SubmissionConflict
_eval_jobs = EvaluationJobs()

def _anthropic_cfg() -> Dict[str, Any]:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise RuntimeError("未设置 ANTHROPIC_API_KEY")
    cfg: Dict[str, Any] = {
        "api_key":  key,
        "model":    os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-20241022").strip(),
    }
    base_url = os.getenv("ANTHROPIC_BASE_URL", "").strip()
    if base_url:
        cfg["base_url"] = base_url
    return cfg


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _eval_orchestrator, _eval_tool_manager, _orchestrator, _memory, _tool_manager, _monitor, _evaluator, _skill_manager, _profile_updater, _mcp_client
    global _sandbox_store, _knowledge_revision

    from core.access import identity
    auth_configured = identity("") is not None  # 同时验证生产鉴权配置
    _sandbox_store = None
    if env_bool("SERVICEPILOT_SANDBOX_ENABLED"):
        if not auth_configured:
            raise RuntimeError("启用业务沙盒需要配置 SERVICEPILOT_API_TOKENS 或 ZHIYING_API_TOKENS")
        sandbox_store = SandboxStore(pathlib.Path(_ROOT) / "data" / "sandbox" / "business.sqlite3")
        await asyncio.to_thread(sandbox_store.initialize)
        _sandbox_store = sandbox_store
    print(BANNER, flush=True)

    from agents.agent_orchestrator import AgentOrchestrator, Request, build_shared_rag_tools
    from core.intent_recognizer import IntentRecognizer
    from evaluation.evaluator import EndToEndEvaluator
    from tooling.knowledge_base import KnowledgeBase
    from tooling.tool_manager import MCPToolManager, Tool
    from memory.conversation_memory import MemoryManager
    from monitor.performance_monitor import PerformanceMonitor
    from core.skill_loader import SkillManager

    cfg = _anthropic_cfg()
    logger.info(f"模型: {cfg['model']}  base_url: {cfg.get('base_url', '(官方)')}")

    # 意图识别器（Orchestrator 内部也会创建，这里单独暴露给 Evaluator）
    recognizer = IntentRecognizer(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    # Skills：启动时从目录加载业务能力说明，并在 Agent 调用 LLM 时动态注入。
    skills_dir = env_value("SERVICEPILOT_SKILLS_DIR", str(pathlib.Path(_ROOT) / "skills"))
    max_prompt_chars = env_value("SERVICEPILOT_SKILLS_MAX_PROMPT_CHARS", "5000")
    _skill_manager = SkillManager(
        root_dir=skills_dir,
        max_prompt_chars=int(max_prompt_chars),
    )
    _skill_manager.load()

    # Agent 编排器
    _orchestrator = AgentOrchestrator(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        skill_manager=_skill_manager,
    )

    # 记忆管理器（Redis 工作记忆 + ChromaDB 情景记忆/用户画像）
    _memory = MemoryManager(
        redis_url=os.getenv("REDIS_URL", "redis://redis:6379/0"),
        chroma_host=os.getenv("CHROMA_HOST", "chromadb"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/app/data/chroma"),
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )
    _knowledge_revision = KnowledgeRevision(_memory._redis)

    # MCP 工具管理器 + RAG 知识库（基于 ChromaDB 的真实检索）
    _tool_manager = MCPToolManager(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        shared_cache=_memory._redis,
        cache_namespace="prod",
    )
    kb = KnowledgeBase(
        chroma_host=os.getenv("CHROMA_HOST", "chromadb"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/app/data/chroma"),
        revision_provider=_knowledge_revision.current,
    )
    _knowledge_revision.publication_token = kb._journal.publication_token
    logger.info(f"知识库已加载: {await kb.doc_count_async()} 个文档片段")

    def knowledge_fallback(params: Dict[str, Any], context: Optional[Dict[str, Any]], error: str):
        query = params.get("query", "")
        return [{
            "title": "知识库降级结果",
            "content": f"知识库暂时不可用，未能完成对“{query}”的语义检索。请稍后重试，或转人工客服确认。",
            "score": 0.0,
            "fallback": True,
            "error": error,
        }]

    _tool_manager.register(Tool(
        name="knowledge_search",
        description="搜索知识库（基于 ChromaDB 向量检索）",
        handler=kb.search_handler,
        schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 2000},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
        cache_ttl=300.0,
        cache_epoch=_knowledge_revision.current,
        supports_rerank=True,
        fallback=knowledge_fallback,
    ))
    from tooling.mcp_client import StandardMCPClient, load_servers
    from tooling.mcp_server import configure
    configure(kb, _tool_manager)
    mcp_config = pathlib.Path(os.getenv("MCP_SERVERS_CONFIG", str(pathlib.Path(_ROOT) / "config/mcp_servers.json")))
    enabled = os.getenv("MCP_EXTERNAL_ENABLED", "true").lower() in {"1", "true", "yes"}
    _mcp_client = StandardMCPClient(_tool_manager, load_servers(mcp_config) if enabled else [], _refresh_agent_tools)
    _refresh_agent_tools()
    await _mcp_client.start()

    # 性能监控（可选启动 Prometheus）
    prom_port = int(os.getenv("PROMETHEUS_PORT", "0")) or None
    _monitor = PerformanceMonitor(
        orchestrator=_orchestrator,
        tool_manager=_tool_manager,
        interval_s=float(os.getenv("MONITOR_INTERVAL", "10")),
        webhook_url=os.getenv("ALERT_WEBHOOK_URL") or None,
        prometheus_port=prom_port,
    )
    await _monitor.start()

    # 评测与线上使用独立路由状态、工具缓存和熔断器。
    _eval_tool_manager = _tool_manager.fork()
    _eval_orchestrator = AgentOrchestrator(api_key=cfg["api_key"], base_url=cfg.get("base_url"),
        model=cfg["model"], skill_manager=_skill_manager)
    _refresh_agent_tools()
    _evaluator = EndToEndEvaluator(
        orchestrator=_eval_orchestrator,
        recognizer=recognizer,
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        baseline_path=os.getenv("EVAL_BASELINE_PATH", "/app/data/eval/baseline.json"),
    )

    from core.concurrency import ProfileUpdater
    _profile_updater = ProfileUpdater(_memory, workers=int(os.getenv("PROFILE_UPDATE_WORKERS", "4")))
    _profile_updater.start()
    logger.info("ServicePilot 已就绪")
    async with standard_mcp_server.session_manager.run():
        try:
            yield
        finally:
            if _stream_turns:
                await asyncio.gather(*_stream_turns, return_exceptions=True)
            await _eval_jobs.close()
            await _profile_updater.close()
            await _mcp_client.close()
            await _monitor.stop()
            if _memory is not None:
                await _memory.close()
            _knowledge_revision = None
            configure(None)
            logger.info("ServicePilot 已关闭")


def _refresh_agent_tools():
    from agents.tools import build_shared_rag_tools
    if _orchestrator is not None and _tool_manager is not None:
        tools = build_shared_rag_tools(_tool_manager)
        if _mcp_client is not None:
            tools.update(_mcp_client.agent_tools())
        if _sandbox_store is not None:
            tools.update(build_sandbox_tools(_sandbox_store))
        _orchestrator.set_shared_tools(tools)
    if _eval_orchestrator is not None:
        from dataclasses import replace
        for name in list(_eval_tool_manager._tools):
            if name not in _tool_manager._tools:
                _eval_tool_manager.unregister(name)
        for name, tool in _tool_manager._tools.items():
            if name not in _eval_tool_manager._tools or _eval_tool_manager._tools[name].handler is not tool.handler or _eval_tool_manager._tools[name].schema != tool.schema:
                _eval_tool_manager.register(replace(tool))
        eval_tools = build_shared_rag_tools(_eval_tool_manager)
        if _mcp_client is not None:
            eval_tools.update(_mcp_client.agent_tools(_eval_tool_manager))
        _eval_orchestrator.set_shared_tools({name: spec for name, spec in eval_tools.items() if spec.retry_safe})


from tooling.mcp_server import http_app as standard_mcp_app, server as standard_mcp_server


# ── FastAPI ───────────────────────────────────────────────────────────────────
app = FastAPI(
    title="ServicePilot｜基于 RAG 的多 Agent 企业服务咨询系统",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs",
)

def _cors_origins() -> List[str]:
    raw = (env_value("SERVICEPILOT_CORS_ORIGINS", "") or "").strip()
    if raw:
        return [origin.strip() for origin in raw.split(",") if origin.strip()]
    return [] if is_production() else ["*"]


app.include_router(refund_review_router(lambda: _sandbox_store))

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def access_control(request: HTTPRequest, call_next):
    from core.access import identity, metrics_authorized
    from fastapi.responses import JSONResponse
    try:
        account = identity(request.headers.get("authorization", ""))
        scrape_access = (request.method == 'GET' and request.url.path == '/metrics'
                         and metrics_authorized(request.headers.get('authorization', '')))
    except (ValueError, TypeError):
        return JSONResponse({"detail": "服务鉴权配置无效"}, status_code=503)
    request.state.account = account
    if account is not None and not scrape_access and request.url.path != "/health" and request.method != "OPTIONS":
        if not account:
            return JSONResponse({"detail": "需要有效 Bearer Token"}, status_code=401)
        reader = request.url.path in {"/chat", "/chat/stream", "/conversation/history", "/search", "/knowledge/stats", "/skills", "/mcp", "/mcp/"}
        reader = reader or (request.method == "GET" and request.url.path.startswith("/sandbox/refund-reviews/"))
        if not reader and account["role"] != "admin":
            return JSONResponse({"detail": "该接口需要管理员权限"}, status_code=403)
    is_chat = request.url.path == "/chat" and request.method == "POST"
    started = time.monotonic()
    if is_chat and _monitor is not None and "requests_total" in _monitor._prom:
        _monitor._prom["requests_total"].inc()
    with collect_performance() if is_chat else nullcontext():
        response = await call_next(request)
    if is_chat:
        elapsed = (time.monotonic() - started) * 1000
        response.headers["Server-Timing"] = f"chat;dur={elapsed:.1f}"
        if _monitor is not None and "chat_latency_ms" in _monitor._prom:
            _monitor._prom["chat_latency_ms"].labels(status=str(response.status_code)).observe(elapsed)
    return response


# ── 请求/响应模型 ─────────────────────────────────────────────────────────────
class ChatRequest(BaseModel):
    message:     str = Field(min_length=1, max_length=12000)
    client_request_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    user_id:     str = "anonymous"
    conv_id:     Optional[str] = None


class ChatResponse(BaseModel):
    conv_id:     str
    request_id:  str = ""
    response:    str
    intent:      str
    intent_group: str = "other"
    agent_type:  str
    agent_types: List[str] = Field(default_factory=list)
    primary_agent: str = ""
    supporting_agents: List[str] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    routing_reason: str = ""
    routing_confidence: float = 0.0
    escalated:   bool
    latency_ms:  float
    knowledge_used: bool = False
    entities: Dict[str, List[str]] = Field(default_factory=dict)
    intent_confidence: float = 0.0
    intent_source_scores: Dict[str, float] = Field(default_factory=dict)
    intent_embedding_source: str = "local-ngram"
    status: Literal["success", "partial", "failed"] = "success"
    retryable: bool = False
    error_code: Optional[str] = None
    performance: Dict[str, Any] = Field(default_factory=dict)


class ToolTraceResponse(BaseModel):
    request_id: str
    found: bool
    trace: Dict[str, Any] = Field(default_factory=dict)


class RecentToolTracesResponse(BaseModel):
    items: List[Dict[str, Any]] = Field(default_factory=list)


# ── 路由 ──────────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    tool = _tool_manager._tools.get('knowledge_search') if _tool_manager else None
    if _orchestrator is None or _memory is None or tool is None:
        raise HTTPException(503, "服务未就绪")
    try:
        async with asyncio.timeout(2):
            memory_ok, knowledge_ok = await asyncio.gather(
                _memory.check_health(), tool.handler.__self__.check_health(),
            )
        if not memory_ok or not knowledge_ok:
            raise ValueError('storage unavailable')
    except Exception:
        raise HTTPException(503, '存储依赖未就绪') from None
    return {"status": "ok", "agents": {} if env_value("SERVICEPILOT_API_TOKENS") else _orchestrator.get_stats()}


@app.get("/skills", tags=["Skills"])
async def skills_summary(request: HTTPRequest, response: Response):
    """查看当前已加载的 Skills，便于确认热加载结果和排查解析错误。"""
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    account = request.state.account
    response.headers["Cache-Control"] = "no-store"
    return _skill_manager.summary(diagnostics=account is None or account["role"] == "admin")


@app.post("/skills/reload", tags=["Skills"])
async def reload_skills():
    """运行时重新扫描 Skill 目录，不需要重启服务。"""
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    _skill_manager.reload()
    if _orchestrator is not None:
        _orchestrator.set_skill_manager(_skill_manager)
    return _skill_manager.summary()


@app.get("/conversation/history")
async def conversation_history(http_request: HTTPRequest,
                               conv_id: str = Query(min_length=1, max_length=128),
                               user_id: str = Query(default="anonymous", min_length=1, max_length=128),
                               include_request_ids: bool = False):
    """Recent committed Redis messages; authenticated identity always owns the read."""
    from fastapi.responses import JSONResponse
    account = getattr(http_request.state, "account", None)
    owner = account["user_id"] if account else user_id
    if _memory is None:
        raise HTTPException(503, "会话存储未就绪")
    try:
        async with asyncio.timeout(3):
            options = {"include_request_ids": True} if include_request_ids else {}
            messages = await _memory.get_history(owner, conv_id, **options)
    except Exception as ex:
        raise HTTPException(503, "历史消息暂不可用，请重试") from ex
    return JSONResponse({"conv_id": conv_id, "messages": messages, "scope": "recent_committed"},
                        headers={"Cache-Control": "no-store"})


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, http_request: HTTPRequest):
    reply = await _run_chat(req, getattr(http_request.state, "account", None))
    if reply.status == "failed":
        return JSONResponse(reply.model_dump(), status_code=503)
    return reply


@app.post("/chat/stream", response_class=StreamingResponse, responses={
    200: {"content": {"text/event-stream": {}}},
})
async def chat_stream(req: ChatRequest, http_request: HTTPRequest):
    account = getattr(http_request.state, "account", None)
    events = asyncio.Queue()

    async def run_turn():
        started = time.monotonic()
        status = 500
        if _monitor is not None and "requests_total" in _monitor._prom:
            _monitor._prom["requests_total"].inc()
        try:
            with collect_performance(), collect_chat_progress(lambda stage: events.put_nowait(("stage", stage))):
                reply = await _run_chat(req, account)
            if reply.status == "failed":
                status = 503
                events.put_nowait(("error", {"status": status, "detail": reply.response,
                                            "retryable": reply.retryable, "response": reply.model_dump()}))
            else:
                status = 200
                events.put_nowait(("final", reply.model_dump()))
        except HTTPException as error:
            status = error.status_code
            events.put_nowait(("error", {"status": status, "detail": error.detail, "retryable": status >= 500}))
        except Exception:
            logger.exception("流式聊天请求失败")
            events.put_nowait(("error", {"status": status, "detail": "请求处理失败，请重试", "retryable": True}))
        finally:
            if _monitor is not None and "chat_latency_ms" in _monitor._prom:
                _monitor._prom["chat_latency_ms"].labels(status=str(status)).observe((time.monotonic() - started) * 1000)

    async def stream():
        # Keep the bounded transaction independent of the response connection.
        # A retry queues behind its lease and observes the same committed receipt.
        turn = asyncio.create_task(run_turn())
        _stream_turns.add(turn)
        turn.add_done_callback(_stream_turns.discard)
        yield ": connected\n\n"
        while True:
            event, data = await events.get()
            yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            if event != "stage":
                break

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def _run_chat(req: ChatRequest, account) -> ChatResponse:
    """
    主对话接口。完整流程：
      记忆读取 → 意图识别 → Agent 路由 → 执行 → 记忆写入
    """
    if _orchestrator is None or _memory is None:
        raise HTTPException(503, "服务未就绪")

    if account:
        req.user_id = account["user_id"]
    parts = req.message.split(maxsplit=1)
    sandbox_command = parts[0] if parts and parts[0] in COMMANDS else None
    sandbox_store = _sandbox_store
    natural_review = sandbox_store is not None and not sandbox_command and asks_review_status(req.message)
    waiting_order_switch = (sandbox_store is not None and bool(account) and not sandbox_command
                            and switched_order_ids(req.message) == [])
    if natural_review or waiting_order_switch:
        sandbox_command = "查询退款核验单"
    if sandbox_command:
        if sandbox_store is None:
            raise HTTPException(404, "业务沙盒未启用")
        if not account:
            raise HTTPException(401, "业务沙盒需要有效 Bearer Token")
    from agents.agent_orchestrator import Request as OrcReq

    client_id = req.client_request_id or str(uuid.uuid4())
    conv_id = req.conv_id or str(uuid.uuid5(uuid.NAMESPACE_URL, req.user_id + ":" + client_id))
    started = time.monotonic()

    try:
        async with asyncio.timeout(POLICY.hard_timeout_s), chat_budget(POLICY.request_s), _memory.conversation(req.user_id, conv_id):
            emit_chat_stage("lease_acquired")
            receipt = await _memory.get_turn_receipt(req.user_id, conv_id, client_id)
            if receipt:
                if receipt["message"] != req.message:
                    raise HTTPException(409, "同一 client_request_id 不能用于不同消息")
                previous = ChatResponse(**receipt["response"])
                if previous.status != "failed" or not previous.retryable:
                    emit_chat_stage("replayed")
                    return previous
            argument = parts[1].strip() if len(parts) > 1 else ""
            history = []
            previous_state = None
            if not sandbox_command and sandbox_store is not None and account and is_review_followup(req.message):
                previous_state = await _memory.get_business_state(req.user_id, conv_id)
                if not previous_state.get("awaiting_order_id"):
                    history = await _memory.get_history(req.user_id, conv_id)
                recent_billing = (
                    history and history[-1]["role"] == "assistant" and history[-1]["content"].startswith(
                        ("沙盒退款核验单 ", "沙盒订单 ", "未找到当前账号下订单 ")
                    )
                )
                if previous_state.get("awaiting_order_id") or recent_billing:
                    natural_review = True
                    sandbox_command = "查询退款核验单"
            if sandbox_command and sandbox_store is not None:
                # 用户确认命令直达 SQLite。写入可重试，Redis 回执丢失时可取回同一核验单。
                try:
                    emit_chat_stage("agent_routing", agents=["billing"], mode="sandbox")
                    if previous_state is None:
                        previous_state = await _memory.get_business_state(req.user_id, conv_id)
                    awaiting_order = previous_state.get("awaiting_order_id", False)
                    review_order = None
                    if natural_review and not waiting_order_switch:
                        current_orders = previous_state.get("entities", {}).get("order_id", [])
                        if not awaiting_order and not current_orders and not history:
                            history = await _memory.get_history(req.user_id, conv_id)
                        argument, review_order = review_lookup_target(
                            req.message, current_orders, history, awaiting_order=awaiting_order,
                        )
                    elif sandbox_command == "查询退款核验单":
                        argument, review_order = review_lookup_target(argument, [], [])
                        if not argument:
                            review_order = None  # The exact command takes a review ID.
                    if waiting_order_switch or (awaiting_order and natural_review and not (argument or review_order)):
                        message, tool, order_id = "请提供要改查的新订单号，例如 ORD- 后接 8 位数字。", None, None
                    else:
                        message, tool, order_id = await run_sandbox_command(
                            sandbox_store, req.user_id, sandbox_command, argument, review_order=review_order,
                        )
                    request_id = str(uuid.uuid4())
                    state = None
                    if order_id:
                        state = merge_state(previous_state, {"order_id": [order_id]}, "billing", req.message, request_id)
                    elif waiting_order_switch or awaiting_order:
                        state = {"domain": "commerce", "entities": {}, "sources": {}, "awaiting_order_id": True}
                    elif sandbox_command == "查询退款核验单" and ("RFD-" in req.message.upper() or "ORD-" in req.message.upper()):
                        # An unresolved explicit reference must not revive the previous case on the next turn.
                        state = {}
                    response = ChatResponse(
                        conv_id=conv_id, request_id=request_id, response=message,
                        intent="billing", intent_group="billing", agent_type="billing",
                        entities=state["entities"] if state else {},
                        agent_types=["billing"], primary_agent="billing", tools_used=[tool] if tool else [],
                        routing_reason="沙盒聊天命令", escalated=False,
                        latency_ms=round((time.monotonic() - started) * 1000, 1),
                    )
                    emit_chat_stage("committing")
                    await _memory.commit_turn(req.user_id, conv_id, client_id, req.message, response.model_dump(), state=state)
                except (sqlite3.Error, RedisError) as ex:
                    logger.warning("沙盒轮次暂时无法完成", exc_info=True)
                    raise HTTPException(503, "业务沙盒暂时不可用，请使用相同 client_request_id 重试") from ex
                return response
            # 1. 读取记忆上下文
            with measure_stage("memory_read"):
                mem_ctx = await _memory.get_context(req.user_id, conv_id, query=req.message)

            # 2. 构建编排请求（含对话历史，用于意图识别上下文）
            history = [
                {"role": m.role.value, "content": m.content}
                for m in mem_ctx.recent_messages[-5:]
            ] if mem_ctx.recent_messages else None

            with measure_stage("intent"):
                intent_result = await _orchestrator.recognize_intent(req.message, history=history)
            emit_chat_stage("intent_recognized", intent=intent_result.intent.value)
            full_context = mem_ctx.to_prompt_text()

            orch_req = OrcReq(
                message=req.message,
                user_id=req.user_id,
                conv_id=conv_id,
                context=full_context,
                history=history,
                entities=intent_result.entities,
                intent=intent_result.intent,
                intent_group=intent_result.intent_group,
                urgency=intent_result.urgency,
                intent_confidence=intent_result.confidence,
                conversation_state=getattr(mem_ctx, "state", {}),
                authenticated=bool(account),
            )

            async def before_unsafe_tool(name):
                # 在产生副作用之前持久化；超时/崩溃后同一 ID 不会重放未知结果。
                marker = ChatResponse(conv_id=conv_id, request_id=orch_req.request_id,
                    response="该请求涉及可能修改数据的工具，请先核验执行结果再发起新的请求。",
                    intent=intent_result.intent.value, agent_type="unknown", escalated=False,
                    latency_ms=(time.monotonic() - started) * 1000,
                    status="failed", retryable=False, error_code="tool_outcome_unknown")
                await _memory.commit_turn(req.user_id, conv_id, client_id, req.message, marker.model_dump())
            orch_req.before_unsafe_tool = before_unsafe_tool

            # 3. 执行
            with measure_stage("agent_execution"):
                result = await _orchestrator.run(orch_req)

            response = ChatResponse(
                conv_id=conv_id,
                request_id=result.request_id,
                response=result.response,
                intent=result.intent.value if result.intent else "other",
                intent_group=intent_result.intent_group,
                agent_type=result.agent_type.value,
                agent_types=[agent_type.value for agent_type in result.agent_types],
                primary_agent=result.primary_agent.value if result.primary_agent else result.agent_type.value,
                supporting_agents=[agent_type.value for agent_type in result.supporting_agents],
                tools_used=result.tools_used,
                routing_reason=result.routing_reason,
                routing_confidence=result.routing_confidence,
                escalated=result.escalated,
                latency_ms=round((time.monotonic() - started) * 1000, 1),
                knowledge_used=any(t.get("tool_name") == "search_knowledge_base" and t.get("result_success") is True for t in result.tool_traces),
                entities=orch_req.entities,
                intent_confidence=round(intent_result.confidence, 4),
                intent_source_scores=intent_result.source_scores,
                intent_embedding_source=getattr(intent_result, "embedding_source", "local-ngram"),
                status=result.status,
                retryable=result.retryable,
                error_code=result.error_code,
                performance=performance_snapshot(),
            )
            emit_chat_stage("committing")
            await _memory.commit_turn(req.user_id, conv_id, client_id, req.message, response.model_dump(),
                                      _orchestrator.get_tool_trace(result.request_id), state=orch_req.conversation_state)
            if response.status != "failed" and _profile_updater is not None:
                _profile_updater.submit(req.user_id, conv_id)
            return response
    except TimeoutError as ex:
        raise HTTPException(504, "本轮处理超过 50 秒，请使用相同 client_request_id 重试") from ex
    except (ConversationBusyError, LeaseLostError) as ex:
        raise HTTPException(503, str(ex)) from ex


@app.get("/monitor")
async def monitor_summary():
    """实时监控摘要：Agent 成功率、工具统计、告警、优化建议。"""
    if _monitor is None:
        raise HTTPException(503, "服务未就绪")
    return _monitor.summary()


@app.get("/trace/tool/{request_id}", response_model=ToolTraceResponse)
async def get_tool_trace(request_id: str):
    """查看某次请求的工具调用明细。"""
    if _orchestrator is None:
        raise HTTPException(503, "服务未就绪")
    trace = await _memory.get_trace(request_id) if _memory else None
    trace = trace or _orchestrator.get_tool_trace(request_id)
    return ToolTraceResponse(
        request_id=request_id,
        found=trace is not None,
        trace=trace or {},
    )


@app.get("/trace/tools", response_model=RecentToolTracesResponse)
async def list_recent_tool_traces(limit: int = 20):
    """查看最近 N 次请求的工具调用明细。"""
    if _orchestrator is None:
        raise HTTPException(503, "服务未就绪")
    return RecentToolTracesResponse(items=await _memory.recent_traces(limit) if _memory else _orchestrator.get_recent_tool_traces(limit=limit))


@app.get("/metrics")
async def prometheus_metrics():
    """Prometheus 指标入口。"""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/search")
async def search(query: str = Query(min_length=1, max_length=2000), top_k: int = Query(default=5, ge=1, le=20)):
    """
    演示检索优化链路：查询改写 → 并行召回 → 重排 → Top-K。
    展示 MCP 工具调用的核心亮点。
    """
    if _tool_manager is None:
        raise HTTPException(503, "服务未就绪")
    result = await _tool_manager.search_with_rewrite("knowledge_search", query, top_k=top_k)
    return {"query": query, "results": result.data, "reranked": result.reranked, "cached": result.cached,
            "success": result.success}


class DocInput(BaseModel):
    """单篇文档输入。"""
    title:   str
    content: str
    document_id: Optional[str] = None
    chunk_strategy: ChunkStrategy | None = None


class BatchDocInput(BaseModel):
    """批量文档导入请求体。"""
    documents: List[DocInput]


class EvalIntentInput(BaseModel):
    """意图识别评测用例。"""
    message: str
    expected_intent: str
    context: Optional[Dict[str, Any]] = None


class EvalTurnReference(BaseModel):
    reference_answer: Optional[str] = Field(default=None, max_length=12000)
    evidence: Optional[str] = Field(default=None, max_length=20000)


class EvalDialogInput(BaseModel):
    """对话质量评测用例。question 单轮，turns 多轮。"""
    question: Optional[str] = None
    reference_answer: Optional[str] = Field(default=None, max_length=12000)
    evidence: Optional[str] = Field(default=None, max_length=20000)
    turns: Optional[List[str]] = Field(default=None, max_length=50)
    turn_references: Optional[List[EvalTurnReference]] = Field(default=None, max_length=50)
    user_id: Optional[str] = None
    conv_id: Optional[str] = None
    expected_agent: Optional[Literal["general", "technical", "billing", "escalation"]] = None
    expected_agents: List[Literal["general", "technical", "billing", "escalation"]] = Field(default_factory=list, max_length=4)
    expected_intent: Optional[str] = None
    required_tools: List[str] = Field(default_factory=list, max_length=20)
    expected_entities: Dict[str, List[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_turn_references(self):
        count = len(self.turns) if self.turns else (1 if self.question else 0)
        if self.turn_references is not None and len(self.turn_references) != count:
            raise ValueError("turn_references 必须与对话轮次数量一致")
        return self


class EvalRunInput(BaseModel):
    """评测请求。为空时使用内置默认用例。"""
    intent_cases: Optional[List[EvalIntentInput]] = Field(default=None, max_length=200)
    dialog_cases: Optional[List[EvalDialogInput]] = Field(default=None, max_length=100)


async def _knowledge_mutation(method, *args, kb=None):
    revision = _knowledge_revision
    managers = (_tool_manager, _eval_tool_manager)

    async def write():
        try:
            async with revision.mutation() if revision is not None else nullcontext() as marker:
                journal = getattr(kb, "_journal", None)
                if journal is None:
                    return await method(*args)
                from tooling.knowledge_publications import active_publication
                try:
                    writer = await asyncio.to_thread(journal.begin)
                except LeaseLostError:
                    raise
                except Exception as ex:
                    raise PublicationUnconfirmed() from ex
                if revision is not None:
                    await revision.check_writer(marker)
                token = active_publication.set(writer)
                try:
                    return await method(*args)
                except asyncio.CancelledError:
                    writer.closed.set()
                    await asyncio.to_thread(writer.revoke)
                    raise
                except Exception as ex:
                    if writer.unconfirmed_sequence is not None:
                        raise PublicationUnconfirmed(writer.unconfirmed_sequence) from ex
                    raise
                finally:
                    active_publication.reset(token)
        except (RedisError, ConversationBusyError, LeaseLostError, PublicationUnconfirmed) as ex:
            raise HTTPException(503, "知识库变更状态暂时不可用，请刷新后确认") from ex
        finally:
            for manager in managers:
                if manager is not None:
                    manager.invalidate_cache("knowledge_search")

    # A running Chroma write can outlive cancellation of the HTTP waiter.
    task = asyncio.create_task(write())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        raise


@app.post("/knowledge/add", tags=["知识库"])
async def add_knowledge(body: BatchDocInput):
    """
    批量导入文档到知识库。

    文档会切成至多 500 字的片段，可指定 chunk_strategy。ChromaDB 内置模型自动向量化。

    示例请求体：
    ```json
    {
      "documents": [
        {"title": "退款政策", "content": "用户在购买后 7 天内可以申请无理由退款..."},
        {"title": "配送说明", "content": "标准配送 3-5 个工作日..."}
      ]
    }
    ```
    """
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__
    try:
        count = await _knowledge_mutation(kb.add_documents_async, [d.model_dump(exclude_none=True) for d in body.documents], kb=kb)
    except ValueError as ex:
        raise HTTPException(400, str(ex)) from ex
    total = await kb.doc_count_async()
    return {"message": f"成功导入 {count} 个文档片段", "added_chunks": count, "total_chunks": total}


@app.post("/knowledge/upload", tags=["知识库"])
async def upload_knowledge(file: UploadFile = File(...)):
    """
    上传文件导入知识库。

    支持格式：
    - `.txt` / `.md`：整个文件作为一篇文档，文件名作为标题。Markdown 自动使用 markdown-v1
    - `.json`：JSON 数组格式 `[{"title": "...", "content": "..."}, ...]`，可按文档指定 chunk_strategy

    文件大小限制：10MB
    """
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__

    filename = file.filename or "unknown"
    suffix = pathlib.Path(filename).suffix.lower()
    if suffix not in {".txt", ".md", ".json"}:
        raise HTTPException(400, "仅支持 .txt、.md、.json 文件")
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "文件大小超过 10MB 限制")

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as ex:
        raise HTTPException(400, "文件编码无效，请另存为 UTF-8 后重新上传") from ex
    if suffix == ".json":
        import json as _json
        try:
            docs = _json.loads(text)
            if not isinstance(docs, list):
                raise HTTPException(400, "JSON 文件应为数组格式: [{title, content}, ...]")
        except _json.JSONDecodeError as e:
            raise HTTPException(400, f"JSON 解析失败: {e}")
    else:
        # txt / md：整个文件作为一篇文档
        title = filename.rsplit(".", 1)[0] if "." in filename else filename
        docs = [{"title": title, "content": text}]
        if suffix == ".md":
            docs[0]["chunk_strategy"] = MARKDOWN_CHUNKING

    try:
        validated = [DocInput.model_validate(doc).model_dump(exclude_none=True) for doc in docs]
        count = await _knowledge_mutation(kb.add_documents_async, validated, kb=kb)
    except ValueError as ex:
        raise HTTPException(400, "文档格式不正确：需要非空 title、content，可选 document_id、chunk_strategy") from ex
    total = await kb.doc_count_async()
    return {
        "message": f"文件 {filename} 导入成功",
        "added_chunks": count,
        "total_chunks": total,
    }


def _knowledge_documents_store():
    tool = _tool_manager._tools.get('knowledge_search') if _tool_manager else None
    if tool is None:
        raise HTTPException(503, '知识库未初始化')
    return tool.handler.__self__


async def _knowledge_document_operation(method, *args, mutate=False, kb=None):
    from fastapi.responses import JSONResponse
    from tooling.knowledge_documents import DocumentMissing, DocumentConflict, DocumentLimit
    try:
        data = (await _knowledge_mutation(asyncio.to_thread, method, *args, kb=kb)
                if mutate else await asyncio.to_thread(method, *args))
        return JSONResponse(data, headers={'Cache-Control': 'no-store'})
    except HTTPException:
        raise
    except DocumentMissing as ex:
        raise HTTPException(404, '文档不存在，请刷新列表') from ex
    except DocumentConflict as ex:
        raise HTTPException(409, '文档已变化或片段信息不完整，请刷新核验后再删除') from ex
    except DocumentLimit as ex:
        raise HTTPException(503, '知识片段超过管理界面上限（5000），请缩小知识库后重试') from ex
    except Exception as ex:
        raise HTTPException(503, '知识管理操作未完成，请刷新核对后重试') from ex


@app.get('/knowledge/documents', tags=['知识库'])
async def list_knowledge_documents():
    return await _knowledge_document_operation(_knowledge_documents_store().list_documents)


@app.get('/knowledge/documents/{document_id}', tags=['知识库'])
async def get_knowledge_document(document_id: str = ApiPath(pattern=r'^[0-9a-f]{64}$')):
    return await _knowledge_document_operation(_knowledge_documents_store().get_document, document_id)


@app.delete('/knowledge/documents/{document_id}', tags=['知识库'])
async def delete_knowledge_document(document_id: str = ApiPath(pattern=r'^[0-9a-f]{64}$'),
                                    expected_version: str = Query(pattern=r'^[0-9a-f]{64}$')):
    kb = _knowledge_documents_store()
    def remove():
        return dict(document_id=document_id, deleted_chunks=kb.delete_document(document_id, expected_version))
    return await _knowledge_document_operation(remove, mutate=True, kb=kb)


@app.get("/knowledge/stats", tags=["知识库"])
async def knowledge_stats():
    """查看知识库统计信息（文档片段总数）。"""
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__
    return {"total_chunks": await kb.doc_count_async()}


class RagRunInput(BaseModel):
    model_config = {"extra": "forbid"}
    suite: Literal["agent-dev-v1"] = "agent-dev-v1"


@app.post("/eval/rag/run", status_code=202)
async def run_rag_eval(body: Optional[RagRunInput] = None):
    from evaluation.agent_evaluation import run_agents
    run_id = uuid.uuid4().hex
    try:
        return await _eval_jobs.admit(lambda progress: run_agents(progress=progress, run_id=run_id), run_id=run_id)
    except RuntimeError:
        raise HTTPException(429, "评测队列已满，请稍后再试")


@app.get("/eval/rag/runs")
async def rag_runs():
    from evaluation.agent_evaluation import list_agent_runs
    return list_agent_runs()


@app.get("/eval/rag/runs/{run_id}")
async def rag_run(run_id: str):
    import re
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id):
        raise HTTPException(400, "无效运行 ID")
    from evaluation.agent_evaluation import read_agent_run
    try:
        return read_agent_run(run_id)
    except FileNotFoundError:
        raise HTTPException(404, "评测报告不存在")
    except (ValueError, OSError):
        raise HTTPException(400, "报告路径或协议无效")


@app.post("/eval/run", status_code=202)
async def run_eval(request: HTTPRequest, body: Optional[EvalRunInput] = None,
                   idempotency_key: Optional[uuid.UUID] = Header(default=None)):
    if _evaluator is None:
        raise HTTPException(503, "服务未就绪")
    snapshot = body.model_copy(deep=True) if body else None
    redis = getattr(_memory, '_redis', None)
    if redis is None:
        raise HTTPException(503, '评测提交记录暂时不可用，请用原操作编号重试')
    try:
        return await _eval_jobs.admit(
            lambda progress: _execute_eval(snapshot, progress),
            operation=idempotency_key or uuid.uuid4(), redis=redis,
            owner=(request.state.account or {}).get('user_id'),
            payload=snapshot.model_dump(exclude_none=True) if snapshot else {},
        )
    except SubmissionConflict as ex:
        raise HTTPException(409, str(ex)) from ex
    except RedisError as ex:
        raise HTTPException(503, '评测提交记录暂时不可用，请用原操作编号重试') from ex
    except RuntimeError as ex:
        raise HTTPException(429, str(ex)) from ex


@app.get("/eval/jobs/{job_id}")
async def get_eval_job(job_id: str):
    if len(job_id) == 64 and all(c in '0123456789abcdef' for c in job_id):
        redis = getattr(_memory, '_redis', None)
        try:
            if redis is None:
                raise RedisError('evaluation receipt storage unavailable')
            job = await _eval_jobs.lookup(redis, job_id)
        except RedisError as ex:
            raise HTTPException(503, '暂时无法核对原评测，请稍后查询原任务') from ex
        if job and job['status'] == 'pending':
            return JSONResponse(
                {'detail': '原评测尚未确认开始，请使用原操作编号重试', 'code': 'eval_submission_pending'},
                status_code=503, headers={'Retry-After': '2', 'Cache-Control': 'no-store'},
            )
    else:
        # Offline RAG runs and legacy submissions used process-local job IDs.
        job = _eval_jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "评测任务不存在或已过期，请核对任务编号")
    return JSONResponse(job, headers={'Cache-Control': 'no-store'})


class BaselinePromotionInput(BaseModel):
    model_config = {"extra": "forbid"}
    timestamp: str = Field(min_length=1, max_length=80)


@app.post('/eval/baseline')
async def promote_eval_baseline(body: BaselinePromotionInput):
    if _evaluator is None:
        raise HTTPException(503, '服务未就绪')
    reports = [r for r in _evaluator.history if r.timestamp == body.timestamp]
    if len(reports) != 1:
        raise HTTPException(404, '没有唯一对应的本进程评测报告')
    try:
        _evaluator.promote_baseline(reports[0])
    except ValueError as ex:
        raise HTTPException(409, str(ex)) from ex
    except OSError as ex:
        raise HTTPException(503, '基线写入失败，原基线保留') from ex
    return {'timestamp': reports[0].timestamp, 'suite_id': reports[0].suite_id, 'promoted': True}


async def _execute_eval(body: Optional[EvalRunInput] = None, progress=None):
    """运行内置评测用例，返回评测报告。"""
    if _evaluator is None:
        raise HTTPException(503, "服务未就绪")
    from evaluation.evaluator import DEFAULT_DIALOG_CASES, DEFAULT_INTENT_CASES, IntentTestCase

    if body and body.intent_cases is not None:
        intent_cases = [
            IntentTestCase(
                message=c.message,
                expected_intent=c.expected_intent,
                context=c.context,
            )
            for c in body.intent_cases
        ]
    else:
        intent_cases = DEFAULT_INTENT_CASES

    if body and body.dialog_cases is not None:
        dialog_cases = [
            c.model_dump(exclude_none=True)
            for c in body.dialog_cases
        ]
    else:
        dialog_cases = DEFAULT_DIALOG_CASES

    report = await _evaluator.run(
        intent_cases=intent_cases,
        dialog_cases=dialog_cases,
        progress=progress,
    )
    return {
        "timestamp":      report.timestamp,
        "pass_rate":       report.pass_rate,
        "scope":           "orchestrator",
        "status":          report.status,
        "suite_id":        report.suite_id,
        "regression_note": report.regression_note,
        "valid_total":     report.valid_total,
        "evaluation_errors": report.evaluation_errors,
        "total":           report.total,
        "passed":          report.passed,
        "avg_scores":      report.avg_scores,
        "regressions":     report.regressions,
        "recommendations": report.recommendations,
        "results": [
            {
                "test_id": r.test_id,
                "passed": r.passed,
                "scores": r.scores,
                "detail": r.detail,
                "metadata": r.metadata,
            }
            for r in report.results
        ],
    }


class MCPCallInput(BaseModel):
    name: str
    arguments: Dict[str, Any] = Field(default_factory=dict)


@app.get("/integrations/embedding", tags=["Embedding"])
async def embedding_status():
    if _orchestrator is None:
        raise HTTPException(503, "服务未就绪")
    recognizer = _orchestrator._intent_recognizer
    return {**recognizer._embedding.status(), 'branch_enabled': recognizer._embedding_enabled}


class EmbeddingCheckInput(BaseModel):
    message: str = Field(default='这笔钱能退给我吗？', min_length=1, max_length=2000)


@app.post('/integrations/embedding/check', tags=['Embedding'])
async def embedding_check(req: EmbeddingCheckInput):
    """仅运行意图向量分支，验证模板和问题的实际来源，不调用聊天模型。"""
    if _orchestrator is None:
        raise HTTPException(503, '服务未就绪')
    return await _orchestrator._intent_recognizer.check_embedding(req.message)


@app.get("/integrations/mcp", tags=["MCP"])
async def mcp_status():
    """查看外部标准 MCP 连接状态和已发现的白名单工具。"""
    if _mcp_client is None:
        raise HTTPException(503, "MCP 尚未初始化")
    return _mcp_client.summary()


@app.post("/integrations/mcp/call", tags=["MCP"])
async def mcp_call(body: MCPCallInput):
    """调试已配置的外部 MCP 工具，无需先调用 LLM。"""
    if _mcp_client is None or _tool_manager is None:
        raise HTTPException(503, "MCP 尚未初始化")
    if not _mcp_client.owns_tool(body.name):
        raise HTTPException(404, "MCP 工具未连接或未在配置白名单中")
    result = await _tool_manager.call(body.name, body.arguments)
    return {"success": result.success, "data": result.data, "error": result.error,
            "cached": result.cached, "latency_ms": round(result.latency_ms, 1)}


app.mount("/mcp", standard_mcp_app)


# ── 交互式 CLI ────────────────────────────────────────────────────────────────
async def _cli():
    print(BANNER)
    print("ServicePilot CLI — 输入 quit 退出\n")

    from agents.agent_orchestrator import AgentOrchestrator, Request
    from memory.conversation_memory import MemoryManager, MsgRole
    from core.skill_loader import SkillManager

    cfg = _anthropic_cfg()
    skill_manager = SkillManager(
        root_dir=env_value("SERVICEPILOT_SKILLS_DIR", str(pathlib.Path(_ROOT) / "skills")),
        max_prompt_chars=int(env_value("SERVICEPILOT_SKILLS_MAX_PROMPT_CHARS", "5000")),
    )
    skill_manager.load()
    orch = AgentOrchestrator(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        skill_manager=skill_manager,
    )
    mem  = MemoryManager(
        redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        chroma_host=os.getenv("CHROMA_HOST", "localhost"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/tmp/chroma"),
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    from tooling.tool_manager import MCPToolManager, Tool
    from tooling.knowledge_base import KnowledgeBase
    from tooling.mcp_client import StandardMCPClient, load_servers
    from agents.tools import build_shared_rag_tools
    manager = MCPToolManager(**cfg)
    kb = KnowledgeBase(chroma_host=os.getenv("CHROMA_HOST", "localhost"),
                       chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
                       chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/tmp/chroma"))
    manager.register(Tool(name="knowledge_search", description="本地知识库检索",
                          handler=kb.search_handler, schema={"type":"object", "properties":{
                              "query":{"type":"string"}, "top_k":{"type":"integer", "minimum":1}},
                              "required":["query"]}, cache_ttl=300, supports_rerank=True))
    bridge = None
    def refresh():
        tools = build_shared_rag_tools(manager)
        if bridge is not None:
            tools.update(bridge.agent_tools())
        orch.set_shared_tools(tools)
    path = pathlib.Path(os.getenv("MCP_SERVERS_CONFIG", str(pathlib.Path(_ROOT) / "config/mcp_servers.json")))
    enabled = os.getenv("MCP_EXTERNAL_ENABLED", "true").lower() in {"1", "true", "yes"}
    bridge = StandardMCPClient(manager, load_servers(path) if enabled else [], refresh)
    refresh()
    await bridge.start()

    user_id, conv_id = "cli_user", str(uuid.uuid4())

    try:
        while True:
            try:
                msg = (await asyncio.to_thread(input, "你: ")).strip()
            except (EOFError, KeyboardInterrupt):
                print("\n再见 ʕ•ᴥ•ʔ")
                break
            if not msg or msg.lower() in ("quit", "exit", "退出"):
                print("再见 ʕ•ᴥ•ʔ")
                break

            ctx = await mem.get_context(user_id, conv_id, query=msg)
            history = [
                {"role": m.role.value, "content": m.content}
                for m in ctx.recent_messages[-5:]
            ] if ctx.recent_messages else None
            req = Request(message=msg, user_id=user_id, conv_id=conv_id, context=ctx.to_prompt_text(), history=history)
            result = await orch.run(req)

            await mem.add_message(user_id, conv_id, MsgRole.USER, msg)
            await mem.add_message(user_id, conv_id, MsgRole.ASSISTANT, result.response)

            print(f"\nServicePilot [{result.agent_type.value}]: {result.response}\n")
    finally:
        await bridge.close()
        await manager._client.close()
        await mem.close()


if __name__ == "__main__":
    if "--cli" in sys.argv:
        asyncio.run(_cli())
    else:
        uvicorn.run(
            "api.main:app",
            host=os.getenv("API_HOST", "0.0.0.0"),
            port=int(os.getenv("API_PORT", "8000")),
            reload=os.getenv("APP_ENV") == "development",
        )
