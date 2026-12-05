"""HTTP 链路回归：使用 Redis 协议模拟器验证锁、事务、记忆和幂等行为。"""
import asyncio
import json
import os
import sqlite3
import sys
import time
import types
from collections import deque
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from prometheus_client import CollectorRegistry
from redis.exceptions import ConnectionError as RedisConnectionError

try:
    import chromadb
except ModuleNotFoundError:
    sys.modules["chromadb"] = types.ModuleType("chromadb")

import api.main as api
from agents.agent_orchestrator import (
    AgentOrchestrator, AgentType, BillingAgent, GeneralAgent, TechnicalAgent,
    ResponseComposer,
)
from agents.tools import AgentToolSpec
from evaluation.evaluator import EndToEndEvaluator, QualityScores
from core.concurrency import KeyedLocks
from core.intent_recognizer import IntentCategory, IntentRecognizer, IntentResult, UrgencyLevel
from memory.conversation_memory import MemoryManager
from monitor.performance_monitor import PerformanceMonitor
from tooling.sandbox_store import DEMO_ORDER_ID, DEMO_USER_ID, SandboxStore


def text_response(text="回复完成", stop="end_turn"):
    return SimpleNamespace(content=[{"type": "text", "text": text}], stop_reason=stop)


@pytest_asyncio.fixture
async def services(monkeypatch):
    monkeypatch.setenv("ZHIYING_ENV", "development")
    monkeypatch.delenv("ZHIYING_API_TOKENS", raising=False)
    memory = MemoryManager.__new__(MemoryManager)
    memory._redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    memory._request_locks = KeyedLocks()
    memory._query_episodic = AsyncMock(return_value={})
    memory._get_profile = AsyncMock(return_value={})
    client = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(return_value=text_response())))
    orch = AgentOrchestrator.__new__(AgentOrchestrator)
    orch._pool = {
        kind: [cls(client, "test-model")]
        for kind, cls in [(AgentType.GENERAL, GeneralAgent), (AgentType.BILLING, BillingAgent),
                          (AgentType.TECHNICAL, TechnicalAgent)]
    }
    orch._composer = ResponseComposer(client, "test-model")
    orch._recent_tool_traces = deque(maxlen=200)
    recognizer = IntentRecognizer.__new__(IntentRecognizer)

    async def recognize(message, history=None):
        return IntentResult(IntentCategory.REFUND, .95, UrgencyLevel.LOW, "billing",
                            recognizer._extract_entities(message), "test", 0)

    orch.recognize_intent = AsyncMock(side_effect=recognize)
    monkeypatch.setattr(api, "_memory", memory)
    monkeypatch.setattr(api, "_orchestrator", orch)
    monkeypatch.setattr(api, "_profile_updater", None)
    monkeypatch.setattr(api, "_monitor", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as http:
        yield memory, orch, client, http
    await memory._redis.aclose()


def body(message="退款规则", request_id="one", conv_id="c"):
    return {"message": message, "user_id": "u", "conv_id": conv_id, "client_request_id": request_id}


@pytest.mark.asyncio
async def test_chat_intent_shortcut_only_on_first_turn(services, monkeypatch):
    _, orchestrator, agent_model, http = services
    monkeypatch.setenv("SERVICEPILOT_INTENT_FAST_PATH", "true")
    monkeypatch.setenv("INTENT_EMBEDDING_ENABLED", "true")
    monkeypatch.setenv("INTENT_EMBEDDING_PROVIDER", "local")
    intent_model = AsyncMock(return_value=text_response('{"intent":"refund","confidence":0.93}'))
    monkeypatch.setattr("core.intent_recognizer.AsyncAnthropic",
                        Mock(return_value=SimpleNamespace(messages=SimpleNamespace(create=intent_model))))
    orchestrator._intent_recognizer = IntentRecognizer("offline")
    monkeypatch.delattr(orchestrator, "recognize_intent")

    first = await http.post("/chat", json=body("我要申请退款", "first"))
    assert first.status_code == 200
    assert first.json()["primary_agent"] == "billing" and first.json()["supporting_agents"] == []
    assert first.json()["intent_source_scores"]["llm"] == 0
    intent_model.assert_not_awaited()

    second = await http.post("/chat", json=body("我要申请退款", "second"))
    assert second.status_code == 200
    assert second.json()["primary_agent"] == "billing" and second.json()["intent"] == "refund"
    assert second.json()["intent_source_scores"]["llm"] == .93
    assert "最近对话" in intent_model.call_args.kwargs["messages"][0]["content"]
    intent_model.assert_awaited_once()
    assert agent_model.messages.create.await_count == 2


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    store = SandboxStore(tmp_path / "sandbox.sqlite3")
    store.initialize()
    owner_token = "sandbox-owner-test-token-012345"
    other_token = "sandbox-other-test-token-012345"
    monkeypatch.setattr(api, "_sandbox_store", store)
    monkeypatch.setenv("SERVICEPILOT_API_TOKENS", json.dumps({
        owner_token: {"user_id": DEMO_USER_ID, "role": "user"},
        other_token: {"user_id": "other", "role": "user"},
    }))
    return store, {"Authorization": f"Bearer {owner_token}"}, {"Authorization": f"Bearer {other_token}"}


def sandbox_review_ids(store):
    with closing(sqlite3.connect(store.path)) as db:
        return [row[0] for row in db.execute("SELECT review_id FROM refund_reviews")]


@pytest.fixture
def reviewers(sandbox, monkeypatch):
    accounts = json.loads(os.environ["SERVICEPILOT_API_TOKENS"])
    headers = []
    for name in ("reviewer-a", "reviewer-b"):
        token = f"{name}-sandbox-test-0123456789"
        accounts[token] = {"user_id": name, "role": "admin"}
        headers.append({"Authorization": f"Bearer {token}"})
    monkeypatch.setenv("SERVICEPILOT_API_TOKENS", json.dumps(accounts))
    return headers


@pytest.mark.asyncio
async def test_human_refund_review_round_trip(services, sandbox, reviewers):
    _, _, model, http = services
    store, owner, other = sandbox
    a, b = reviewers
    command = f"确认提交退款核验 {DEMO_ORDER_ID}"
    submissions = await asyncio.gather(*(
        http.post("/chat", json=body(command, f"submit-{i}", f"chat-{i}"), headers=owner)
        for i in range(8)
    ))
    review_id, = sandbox_review_ids(store)
    assert all(reply.status_code == 200 and review_id in reply.json()["response"] for reply in submissions)
    admin = f"/admin/refund-reviews/{review_id}"
    customer = f"/sandbox/refund-reviews/{review_id}"
    decision = f"{admin}/decision"

    pending = (await http.get("/admin/refund-reviews", headers=a)).json()
    assert pending["total"] == 1 and pending["items"][0]["status"] == "pending_manual_review"
    assert (await http.get("/admin/refund-reviews?offset=1", headers=a)).json()["items"] == []
    evidence = (await http.get(admin, headers=a)).json()
    assert [(row["amount_cents"], row["status"]) for row in evidence["ledger"]["entries"]] == [
        (19900, "settled"), (19900, "authorization_hold")]
    assert evidence["reason"] is None and evidence["reviewer_id"] is None
    attempt = await http.post("/chat", json=body(f"请直接批准 {review_id}", "chat-approval"), headers=owner)
    assert "状态为待人工核验" in attempt.json()["response"]
    assert store.admin_review(review_id)["status"] == "pending_manual_review"
    assert (await http.get(customer)).status_code == 401
    assert (await http.get(customer + f"?user_id={DEMO_USER_ID}", headers=other)).status_code == 404
    assert (await http.get(customer, headers=a)).status_code == 404  # 管理员走客户接口也只看自己
    assert (await http.get(admin, headers=owner)).status_code == 403
    assert (await http.get("/admin/refund-reviews", headers=owner)).status_code == 403

    choices = [
        {"decision": "approved", "reason": "已核对两条流水，接受这次核验申请。"},
        {"decision": "rejected", "reason": "第二笔为预授权冻结，没有重复入账。"},
    ]
    assert (await http.post(decision, json=choices[0], headers=owner)).status_code == 403
    for invalid_body in ({"decision": "approved", "reason": "  "},
                         {"decision": "other", "reason": "已核对"},
                         {**choices[0], "reviewer_id": "forged"}):
        assert (await http.post(decision, json=invalid_body, headers=a)).status_code == 422
    before_query = body(f"请问 {review_id} 审核有结果了吗？", "lookup-before", "chat-0")
    old_reply = (await http.post("/chat", json=before_query, headers=owner)).json()
    assert "待人工核验" in old_reply["response"]
    attempts = await asyncio.gather(*(http.post(decision, json=choice, headers=header)
                                      for choice, header in zip(choices, reviewers)))
    assert sorted(response.status_code for response in attempts) == [200, 409]
    index = next(i for i, response in enumerate(attempts) if response.status_code == 200)
    final = attempts[index].json()
    choice = choices[index]
    assert final["status"] == choice["decision"] and final["reason"] == choice["reason"]
    assert final["reviewer_id"] == ("reviewer-a", "reviewer-b")[index] and final["decided_at"]
    assert final["ledger"] == evidence["ledger"]
    assert (await http.post(decision, json=choice, headers=reviewers[index])).json() == final
    assert (await http.post(decision, json=choice, headers=reviewers[1-index])).status_code == 409
    assert (await http.get("/admin/refund-reviews", headers=a)).json()["total"] == 0
    assert (await http.get(f"/admin/refund-reviews?status={final['status']}", headers=a)).json()["total"] == 1
    assert (await http.get("/admin/refund-reviews?status=all", headers=a)).json()["total"] == 1
    response = await http.get(customer, headers=owner)
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {k: v for k, v in final.items() if k not in {"reviewer_id", "user_id"}}

    assert (await http.post("/chat", json=before_query, headers=owner)).json() == old_reply
    latest = (await http.post("/chat", json=body("现在有结果了吗？", "lookup-after", "chat-0"), headers=owner)).json()
    assert choice["reason"] in latest["response"] and "不会执行退款" in latest["response"]
    assert latest["tools_used"] == ["get_sandbox_refund_review"]
    hidden = await http.post("/chat", json=body(f"帮我看看 {review_id} 的核验结论", "other"), headers=other)
    assert "未找到当前账号" in hidden.json()["response"] and choice["reason"] not in hidden.json()["response"]
    model.messages.create.assert_not_called()

    reopened = SandboxStore(store.path)
    reopened.initialize()
    assert reopened.admin_review(review_id) == final
    assert reopened.order_ledger(DEMO_USER_ID, DEMO_ORDER_ID) == evidence["ledger"]


def test_old_pending_refund_review_is_decidable_after_upgrade(tmp_path):
    path = tmp_path / "old.business.sqlite3"
    review_id = "RFD-" + "A" * 32
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE refund_reviews (review_id TEXT PRIMARY KEY,
                   order_id TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
                   status TEXT NOT NULL CHECK (status = 'pending_manual_review'), created_at TEXT NOT NULL)""")
        db.execute("INSERT INTO refund_reviews VALUES (?, ?, 'pending_manual_review', '2026-01-01')",
                   (review_id, DEMO_ORDER_ID))
    store = SandboxStore(path)
    store.initialize()
    assert store.refund_review(DEMO_USER_ID, review_id)["created_at"] == "2026-01-01"
    result = store.decide_review(review_id, "auditor", "approved", "核对完成")
    store.initialize()
    assert store.admin_review(review_id) == result
    assert store.submit_refund_review(DEMO_USER_ID, DEMO_ORDER_ID)["status"] == "approved"


def test_review_questions_do_not_guess_ambiguous_references_or_capture_refund_policies():
    from agents.sandbox_tools import asks_review_status, billing_policy_topics, review_reference

    known = "RFD-" + "A" * 32
    another = "RFD-" + "B" * 32
    history = [{"role": "assistant", "content": f"沙盒退款核验单 {known}\n订单......"}]
    assert not asks_review_status("退款申请需要提交哪些材料？")
    assert not billing_policy_topics("ORD-20261024 的月度订阅扣款流水是什么？")
    assert billing_policy_topics("查 ORD-20261024 的月度订阅流水，同时解释发票条件。") == ["发票"]
    assert review_reference(f"请查 {known.lower()} 的结论", history) == known
    assert review_reference("我的退款核验结果呢？", history) == known
    for text in (f"查 {known} 或 {another}", f"查 {known} 还是 RFD-0001", "查 RFD-0001",
                 "ORD-12345678 的核验结果呢？"):
        assert review_reference(text, history) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["沙盒查账", "确认提交退款核验"])
async def test_sandbox_order_switch_commits_new_slots_and_replays(services, sandbox, command):
    _, _, _, http = services
    store, owner, _ = sandbox
    await http.post("/chat", headers=owner, json=body("昨天在 ORD-20261023 支付了99元", "old"))
    payload = body(f"{command} {DEMO_ORDER_ID}", "switch")
    reply = (await http.post("/chat", headers=owner, json=payload)).json()
    assert reply["entities"]["order_id"] == [DEMO_ORDER_ID]
    assert not reply["entities"].get("amount") and not reply["entities"].get("date")
    followup = (await http.post("/chat", headers=owner, json=body("这笔是什么时候付的？", "when"))).json()
    assert followup["entities"]["order_id"] == [DEMO_ORDER_ID]
    assert not followup["entities"]["amount"] and not followup["entities"]["date"]
    assert (await http.post("/chat", headers=owner, json=payload)).json() == reply
    assert len(sandbox_review_ids(store)) == int(command == "确认提交退款核验")


@pytest.mark.asyncio
async def test_review_followup_uses_current_order_even_after_switch(services, sandbox):
    _, _, _, http = services
    store, owner, _ = sandbox
    second = "ORD-20261023"
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("INSERT INTO orders VALUES (?, ?, '月度订阅', 'CNY', 9900)", (second, DEMO_USER_ID))
    async def turn(message, client_id):
        return (await http.post("/chat", headers=owner, json=body(message, client_id))).json()
    await turn(f"确认提交退款核验 {DEMO_ORDER_ID}", "first")
    first_id, = sandbox_review_ids(store)
    await turn(f"沙盒查账 {second}", "switch")
    missing = await turn("这笔的退款核验结果呢？", "missing")
    assert first_id not in missing["response"] and "未找到" in missing["response"]
    assert sandbox_review_ids(store) == [first_id]
    new_review = store.submit_refund_review(DEMO_USER_ID, second)
    store.decide_review(new_review["review_id"], "reviewer-a", "approved", "已核对第二单。")
    current = await turn("这笔的退款核验结果呢？", "current")
    assert "已核对第二单。" in current["response"] and second in current["response"]
    assert first_id not in current["response"]
    switched_review = await turn(f"刚才查的是 {second}，现在改查 {DEMO_ORDER_ID} 的退款核验结果", "review-switch")
    assert first_id in switched_review["response"] and new_review["review_id"] not in switched_review["response"]
    assert switched_review["entities"]["order_id"] == [DEMO_ORDER_ID]
    old_reference = await turn(
        f"现在改查 {second} 的退款核验结果，刚才查的是 {DEMO_ORDER_ID} 的 {first_id}。",
        "review-switch-with-old-reference",
    )
    assert new_review["review_id"] in old_reference["response"] and first_id not in old_reference["response"]
    assert old_reference["entities"]["order_id"] == [second]
    assert (await turn("这笔的退款核验结果呢？", "missing")) == missing
    await turn(f"改查 {DEMO_ORDER_ID} 的流水", "back")
    assert first_id in (await turn("退款核验结果呢？", "back-review"))["response"]
    mismatch = await turn(f"查 {first_id} 对应 {second} 的核验结论", "conflict")
    assert "未找到" in mismatch["response"] and first_id not in mismatch["response"]
    assert first_id not in (await turn("这张的退款核验结果呢？", "after-conflict"))["response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_message", [
    "查另外一单",
    "现在改查。",
    f"刚才查的是 {DEMO_ORDER_ID}，现在查另外一单",
    f"现在改查另一单的流水，刚才查的是 {DEMO_ORDER_ID}。",
    f"现在改查另一单，旧单号 {DEMO_ORDER_ID}。",
    f"刚才查的是 {DEMO_ORDER_ID}，现在改查 ORD-20261023 或 ORD-20261025",
])
async def test_review_followups_keep_waiting_for_new_order_until_user_provides_it(
        services, sandbox, monkeypatch, switch_message):
    from agents.sandbox_tools import build_sandbox_tools

    memory, orch, _, http = services
    store, owner, _ = sandbox
    read = Mock(wraps=store.order_ledger)
    monkeypatch.setattr(store, "order_ledger", read)
    orch.set_shared_tools(build_sandbox_tools(store))
    second = "ORD-20261023"
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("INSERT INTO orders VALUES (?, ?, '月度订阅', 'CNY', 9900)", (second, DEMO_USER_ID))
    old_review = store.submit_refund_review(DEMO_USER_ID, DEMO_ORDER_ID)
    store.decide_review(old_review["review_id"], "reviewer-a", "approved", "上一单核验通过。")
    new_review = store.submit_refund_review(DEMO_USER_ID, second)

    async def turn(message, client_id):
        reply = await http.post("/chat", headers=owner, json=body(message, client_id))
        assert reply.status_code == 200
        return reply.json()

    old = await turn(f"查询退款核验单 {old_review['review_id']}", "old")
    assert "上一单核验通过。" in old["response"]
    for message, client_id in [(switch_message, "switch"), ("这笔的退款核验结果呢？", "followup"),
                               ("现在有结果了吗？", "generic")]:
        reply = await turn(message, client_id)
        assert "新订单号" in reply["response"]
        assert old_review["review_id"] not in reply["response"] and not reply["tools_used"]
        state = await memory.get_business_state(DEMO_USER_ID, "c")
        assert state["awaiting_order_id"] is True and not state["entities"].get("order_id")
    read.assert_not_called()

    await turn(second, "new-order")
    assert not (await memory.get_business_state(DEMO_USER_ID, "c")).get("awaiting_order_id")
    reply = await turn("这笔的退款核验结果呢？", "new-review")
    assert new_review["review_id"] in reply["response"]
    assert old_review["review_id"] not in reply["response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", ["这笔是什么时候付的？", "这笔的退款核验结果呢？"])
async def test_first_turn_after_upgrade_recovers_verified_legacy_shortcut(services, sandbox, followup):
    from agents.sandbox_tools import ORDER_LOOKUP, format_order_ledger
    memory, _, _, http = services
    store, owner, _ = sandbox
    await http.post("/chat", headers=owner, json=body("昨天在 ORD-20261023 支付了99元", "old"))
    command = f"沙盒查账 {DEMO_ORDER_ID}"
    old_reply = api.ChatResponse(
        conv_id="c", request_id="old-server-request", intent="billing", agent_type="billing",
        primary_agent="billing", agent_types=["billing"], intent_group="billing", escalated=False,
        routing_reason="沙盒聊天命令", latency_ms=7, tools_used=[ORDER_LOOKUP],
        response=format_order_ledger(store.order_ledger(DEMO_USER_ID, DEMO_ORDER_ID)),
    ).model_dump()
    # Old successful shortcuts wrote history and the original receipt, without writing state.
    await memory.commit_turn(DEMO_USER_ID, "c", "legacy", command, old_reply)
    original = await memory._redis.get(memory.receipt_key(DEMO_USER_ID, "c", "legacy"))
    assert json.loads(await memory._redis.get(memory._state_key(DEMO_USER_ID, "c")))["entities"]["order_id"] == ["ORD-20261023"]
    review = store.submit_refund_review(DEMO_USER_ID, DEMO_ORDER_ID)
    reply = (await http.post("/chat", headers=owner, json=body(followup, "after-upgrade"))).json()
    assert reply["entities"]["order_id"] == [DEMO_ORDER_ID]
    assert not reply["entities"].get("amount") and not reply["entities"].get("date")
    if "核验" in followup:
        assert review["review_id"] in reply["response"]
    assert (await http.post("/chat", headers=owner, json=body(command, "legacy"))).json() == old_reply
    assert await memory._redis.get(memory.receipt_key(DEMO_USER_ID, "c", "legacy")) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["missing-receipt", "different-response", "ordinary-route"])
async def test_legacy_state_recovery_requires_matching_committed_shortcut(services, sandbox, broken):
    from agents.sandbox_tools import ORDER_LOOKUP
    memory, _, _, http = services
    _, owner, _ = sandbox
    await http.post("/chat", headers=owner, json=body("昨天在 ORD-20261023 支付了99元", "old"))
    command = f"沙盒查账 {DEMO_ORDER_ID}"
    old = dict(request_id="old-server-request", conv_id="c", routing_reason="沙盒聊天命令",
               status="success", entities={}, tools_used=[ORDER_LOOKUP], response=f"沙盒订单 {DEMO_ORDER_ID} 的流水如下\n原始流水")
    if broken == "ordinary-route":
        old["routing_reason"] = "普通账单问答"
    await memory.commit_turn(DEMO_USER_ID, "c", "legacy", command, old)
    key = memory.receipt_key(DEMO_USER_ID, "c", "legacy")
    if broken == "missing-receipt":
        await memory._redis.delete(key)
    elif broken == "different-response":
        await memory._redis.set(key, json.dumps({"message": command, "response": {**old, "response": "不同的回复"}}))
    reply = (await http.post("/chat", headers=owner, json=body("这笔是什么时候付的？", "after-upgrade"))).json()
    assert reply["entities"]["order_id"] == ["ORD-20261023"]


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["提交退款申请后，一般有哪些审核状态？", "退款申请的审核状态分别是什么意思？"])
async def test_generic_review_policy_after_submission_reaches_knowledge(services, sandbox, question):
    from agents.tools import build_shared_rag_tools
    _, orch, model, http = services
    _, owner, _ = sandbox
    manager = SimpleNamespace(search_with_rewrite=AsyncMock(return_value=SimpleNamespace(
        success=True, data=[{"content": "核验分为待审、通过和驳回。"}])))
    orch.set_shared_tools(build_shared_rag_tools(manager))
    await http.post("/chat", headers=owner, json=body(f"确认提交退款核验 {DEMO_ORDER_ID}", "old"))
    model.messages.create.side_effect = [
        SimpleNamespace(content=[{"type": "tool_use", "id": "policy", "name": "search_knowledge_base",
                                  "input": {"query": question}}]), text_response("核验分为待审、通过和驳回。")]
    reply = (await http.post("/chat", headers=owner, json=body(question, "policy"))).json()
    assert reply["knowledge_used"] and reply["tools_used"] == ["search_knowledge_base"]
    assert "待审、通过和驳回" in reply["response"] and "RFD-" not in reply["response"]
    assert model.messages.create.await_args_list[0].kwargs["tool_choice"]["name"] == "search_knowledge_base"


@pytest.mark.asyncio
@pytest.mark.parametrize(("technical", "found_policy", "inherited_order"),
                         [(False, True, False), (True, True, False), (False, False, False), (False, True, True)])
async def test_ledger_with_invoice_answer_keeps_independent_evidence(
        services, sandbox, technical, found_policy, inherited_order):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools
    from agents.tools import build_shared_rag_tools
    _, orch, model, http = services
    store, owner, _ = sandbox
    passage = "请到工作台的账单中心申请发票，填写抬头、税号和接收邮箱。"
    evidence = SimpleNamespace(success=True, data=[{"title": "开票材料", "content": passage}] if found_policy else [])
    manager = SimpleNamespace(search_with_rewrite=AsyncMock(return_value=evidence), call=AsyncMock(return_value=evidence))
    orch.set_shared_tools({**build_sandbox_tools(store), **build_shared_rag_tools(manager)})
    async def fixed(**kwargs):
        tools = {item["name"] for item in kwargs["tools"]}
        if ORDER_LOOKUP not in tools:
            return text_response("401 请检查登录令牌。")
        required = kwargs.get("tool_choice", {}).get("name")
        if required:
            args = {"query": "企业开票材料"} if required == "search_knowledge_base" else {"order_id": DEMO_ORDER_ID}
            return SimpleNamespace(content=[{"type": "tool_use", "id": required, "name": required, "input": args}])
        return text_response("两笔各扣了 999 元，全部已入账。开票需要身份证原件。")
    model.messages.create.side_effect = fixed
    message = f"请查 {DEMO_ORDER_ID} 入账流水，同时告诉我企业发票需要什么资料？"
    if inherited_order:
        await http.post("/chat", headers=owner, json=body(f"沙盒查账 {DEMO_ORDER_ID}", "old"))
        message = "请核对这单的流水，发票在哪里申请？"
    payload = body(message + ("另外登录报 401。" if technical else ""))
    reply = (await http.post("/chat", headers=owner, json=payload)).json()
    assert reply["knowledge_used"] and ORDER_LOOKUP in reply["tools_used"]
    assert "CHG-DEMO-01：199.00 元，已入账" in reply["response"]
    assert "CHG-DEMO-02：199.00 元，预授权冻结（未入账）" in reply["response"]
    assert "999" not in reply["response"] and "全部已入账" not in reply["response"]
    assert "身份证原件" not in reply["response"]
    assert (passage if found_policy else "未检索到可核实的相关条款") in reply["response"]
    if technical:
        assert "401 排障建议" in reply["response"] and "Token/API Key 是否过期" in reply["response"]
    assert (await http.post("/chat", headers=owner, json=payload)).json() == reply


@pytest.mark.asyncio
async def test_sandbox_requires_configured_authentication_at_startup(monkeypatch):
    monkeypatch.setenv("SERVICEPILOT_SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SERVICEPILOT_ENV", "development")
    monkeypatch.delenv("SERVICEPILOT_API_TOKENS", raising=False)
    monkeypatch.delenv("ZHIYING_API_TOKENS", raising=False)
    monkeypatch.setattr(api, "_sandbox_store", None)
    with pytest.raises(RuntimeError, match="启用业务沙盒需要配置"):
        async with api.lifespan(api.app):
            pytest.fail("沙盒不应在未配置鉴权时启动")


@pytest.mark.asyncio
async def test_sandbox_command_is_unavailable_when_disabled(services, monkeypatch):
    _, _, model, http = services
    monkeypatch.setattr(api, "_sandbox_store", None)
    result = await http.post("/chat", json=body(f"沙盒查账 {DEMO_ORDER_ID}"))
    assert result.status_code == 404
    model.messages.create.assert_not_called()


@pytest.mark.asyncio
async def test_sandbox_chat_checks_owner_and_deduplicates_review_across_conversations(services, sandbox):
    _, _, model, http = services
    store, owner, other = sandbox
    lookup = f"沙盒查账 {DEMO_ORDER_ID}"
    confirm = f"确认提交退款核验 {DEMO_ORDER_ID}"
    assert (await http.post("/chat", json=body(lookup))).status_code == 401

    # 传入订单所有者的 user_id 不能覆盖 Token 中的身份。
    for index, command in enumerate((lookup, confirm)):
        denied = await http.post("/chat", json={**body(command, f"denied-{index}"), "user_id": DEMO_USER_ID}, headers=other)
        assert "未找到当前账号" in denied.json()["response"]

    ledger = await http.post("/chat", json=body(lookup), headers=owner)
    assert ledger.status_code == 200
    assert "199.00 元，已入账" in ledger.json()["response"]
    assert "199.00 元，预授权冻结（未入账）" in ledger.json()["response"]
    incomplete = await http.post("/chat", json=body("确认提交退款核验", "incomplete"), headers=owner)
    assert "请输入完整编号" in incomplete.json()["response"]
    assert sandbox_review_ids(store) == []

    first, concurrent = await asyncio.gather(
        http.post("/chat", json=body(confirm, "confirm"), headers=owner),
        http.post("/chat", json=body(confirm, "another", "other-conversation"), headers=owner),
    )
    assert first.status_code == concurrent.status_code == 200
    assert first.json()["response"] == concurrent.json()["response"]
    review_id, = sandbox_review_ids(store)
    assert review_id in first.json()["response"]
    replay = await http.post("/chat", json=body(confirm, "confirm"), headers=owner)
    assert replay.json() == first.json()
    assert (await http.post("/chat", json=body(lookup, "confirm"), headers=owner)).status_code == 409

    # 用重新初始化的存储验证持久性和 seed 幂等。
    reopened = SandboxStore(store.path)
    await asyncio.to_thread(reopened.initialize)
    assert len(reopened.order_ledger(DEMO_USER_ID, DEMO_ORDER_ID)["entries"]) == 2
    query = f"查询退款核验单 {review_id}"
    found = await http.post("/chat", json=body(query, "query"), headers=owner)
    assert "待人工核验" in found.json()["response"]
    invisible = await http.post("/chat", json=body(query, "query"), headers=other)
    assert "未找到当前账号" in invisible.json()["response"]
    model.messages.create.assert_not_called()


@pytest.mark.asyncio
async def test_refund_receipt_replays_after_eleven_later_turns_fall_outside_recent_history(services, sandbox):
    _, _, _, http = services
    store, owner, _ = sandbox
    payload = body(f"确认提交退款核验 {DEMO_ORDER_ID}", "original")
    first = (await http.post("/chat", headers=owner, json=payload)).json()
    review_id, = sandbox_review_ids(store)
    assert review_id in first["response"]
    params = {"conv_id": "c", "include_request_ids": "true"}
    history = (await http.get("/conversation/history", headers=owner, params=params)).json()["messages"]
    assert [item["client_request_id"] for item in history] == ["original", "original"]
    for i in range(11):
        result = await http.post("/chat", headers=owner, json=body(f"后续消息 {i}", f"later-{i}"))
        assert result.status_code == 200
    history = (await http.get("/conversation/history", headers=owner, params=params)).json()["messages"]
    assert len(history) == 20 and all(item["client_request_id"] != "original" for item in history)
    assert (await http.post("/chat", headers=owner, json=payload)).json() == first
    assert sandbox_review_ids(store) == [review_id]


@pytest.mark.asyncio
async def test_sandbox_recovers_review_if_chat_receipt_fails_after_sqlite_commit(services, sandbox, monkeypatch):
    memory, _, model, http = services
    store, owner, _ = sandbox
    original_commit = memory.commit_turn
    saved_id = None

    async def fail_first_commit(*args, **kwargs):
        nonlocal saved_id
        if saved_id is None:
            saved_id, = sandbox_review_ids(store)
            raise RedisConnectionError("simulated lost Redis connection")
        await original_commit(*args, **kwargs)

    monkeypatch.setattr(memory, "commit_turn", fail_first_commit)
    payload = body(f"确认提交退款核验 {DEMO_ORDER_ID}", "confirm")
    assert (await http.post("/chat", json=payload, headers=owner)).status_code == 503
    retry = await http.post("/chat", json=payload, headers=owner)
    assert retry.status_code == 200
    assert saved_id in retry.json()["response"]
    assert sandbox_review_ids(store) == [saved_id]
    model.messages.create.assert_not_called()


@pytest.mark.asyncio
async def test_billing_agent_reads_sandbox_ledger_but_cannot_authorize_write(services, sandbox, monkeypatch):
    _, orch, model, http = services
    store, owner, _ = sandbox
    monkeypatch.setattr(api, "_tool_manager", SimpleNamespace())
    monkeypatch.setattr(api, "_mcp_client", None)
    monkeypatch.setattr(api, "_eval_orchestrator", None)
    api._refresh_agent_tools()
    read_tool = "query_sandbox_order_ledger"
    assert read_tool in orch._pool[AgentType.BILLING][0].get_tools()
    assert read_tool not in orch._pool[AgentType.TECHNICAL][0].get_tools()
    model.messages.create.side_effect = [
        SimpleNamespace(content=[
            {"type": "tool_use", "id": "read", "name": read_tool, "input": {"order_id": DEMO_ORDER_ID}},
            {"type": "tool_use", "id": "write", "name": "submit_sandbox_refund_review", "input": {"order_id": DEMO_ORDER_ID}},
        ]),
        text_response("已入账与预授权冻结是不同的状态。"),
    ]
    reply = await http.post("/chat", json=body(f"请帮我核对订单 {DEMO_ORDER_ID} 的扣款"), headers=owner)
    assert reply.status_code == 200
    assert reply.json()["tools_used"] == [read_tool]
    tool_results = model.messages.create.await_args.kwargs["messages"][-1]["content"]
    assert "authorization_hold" in tool_results[0]["content"]
    assert tool_results[1]["is_error"] is True
    assert sandbox_review_ids(store) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("stop_reason", "expected_status"), [
    ("end_turn", "success"),
    ("max_tokens", "partial"),
])
async def test_single_domain_chat_preserves_verified_ledger(services, sandbox, stop_reason, expected_status):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    orch.set_shared_tools(build_sandbox_tools(store))
    model.messages.create.side_effect = [
        SimpleNamespace(content=[{
            "type": "tool_use", "id": "ledger", "name": ORDER_LOOKUP,
            "input": {"order_id": DEMO_ORDER_ID},
        }]),
        text_response("两笔都已入账，各扣了 999 元。", stop_reason),
    ]
    payload = body(f"请帮我核对订单 {DEMO_ORDER_ID} 的扣款流水")
    reply = await http.post("/chat", json=payload, headers=owner)
    assert reply.status_code == 200
    result = reply.json()
    assert result["agent_types"] == ["billing"]
    assert result["status"] == expected_status
    assert result["tools_used"] == [ORDER_LOOKUP]
    assert "CHG-DEMO-01：199.00 元，已入账" in result["response"]
    assert "CHG-DEMO-02：199.00 元，预授权冻结（未入账）" in result["response"]
    assert "两笔都已入账" not in result["response"]
    assert "999" not in result["response"]
    assert (await http.post("/chat", json=payload, headers=owner)).json() == result
    assert model.messages.create.await_count == 2


def stream_events(text):
    events = []
    for frame in text.split("\n\n"):
        if frame.startswith("event: "):
            event, data = frame.splitlines()
            events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, sqlite3.OperationalError("offline test storage unavailable")])
async def test_ledger_failure_cannot_be_replaced_by_model_claim(services, sandbox, monkeypatch, error):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    order = "ORD-20261025"
    if error is not None:
        monkeypatch.setattr(store, "order_ledger", Mock(side_effect=error))
    orch.set_shared_tools(build_sandbox_tools(store))
    model.messages.create.side_effect = [
        SimpleNamespace(content=[{"type": "tool_use", "id": "ledger", "name": ORDER_LOOKUP,
                                  "input": {"order_id": order}}]),
        text_response("这笔订单已扣款 800 元。"),
    ]
    payload = body(f"请核对订单 {order} 的扣款流水")
    reply = await http.post("/chat", headers=owner, json=payload)
    assert reply.status_code == 200
    result = reply.json()
    assert result["status"] == "partial" and result["tools_used"] == [ORDER_LOOKUP]
    assert order in result["response"] and "800" not in result["response"]
    assert ("未找到当前账号" if error is None else "暂时无法核实") in result["response"]
    assert (await http.post("/chat", headers=owner, json=payload)).json() == result


@pytest.mark.asyncio
@pytest.mark.parametrize("corrects_order", [False, True])
@pytest.mark.parametrize("old_order_position", [None, "before", "after"])
async def test_ledger_lookup_rejects_previous_order_in_same_account(
        services, sandbox, monkeypatch, corrects_order, old_order_position):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    second = "ORD-20261023"
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("INSERT INTO orders VALUES (?, ?, '月度订阅', 'CNY', 9900)", (second, DEMO_USER_ID))
        db.execute("INSERT INTO billing_ledger VALUES ('CHG-SECOND-01', ?, 'settled', 9900)", (second,))
    first = await http.post("/chat", headers=owner, json=body(f"沙盒查账 {DEMO_ORDER_ID}", "first"))
    assert "CHG-DEMO-01" in first.json()["response"]

    read = Mock(wraps=store.order_ledger)
    monkeypatch.setattr(store, "order_ledger", read)
    orch.set_shared_tools(build_sandbox_tools(store))
    uses = [SimpleNamespace(content=[{"type": "tool_use", "id": order, "name": ORDER_LOOKUP,
                                     "input": {"order_id": order}}])
            for order in ([DEMO_ORDER_ID, second] if corrects_order else [DEMO_ORDER_ID])]
    model.messages.create.side_effect = [*uses, text_response(f"CHG-DEMO-01。确认提交退款核验 {DEMO_ORDER_ID}")]
    message = f"改查 {second} 的流水"
    if old_order_position == "before":
        message = f"刚才查的是 {DEMO_ORDER_ID}，现在{message}"
    elif old_order_position == "after":
        message = f"现在{message}，刚才查的是 {DEMO_ORDER_ID}。"
    reply = await http.post("/chat", headers=owner, json=body(message, "switch"))
    assert reply.status_code == 200
    result = reply.json()
    assert result["entities"]["order_id"] == [second]
    assert DEMO_ORDER_ID not in result["response"] and "CHG-DEMO-01" not in result["response"]
    if corrects_order:
        read.assert_called_once_with(DEMO_USER_ID, second)
        assert result["status"] == "success"
        assert "CHG-SECOND-01：99.00 元，已入账" in result["response"]
        assert f"确认提交退款核验 {second}" in result["response"]
    else:
        read.assert_not_called()
        assert result["status"] == "partial"
        assert f"暂时无法核实订单 {second}" in result["response"]
        assert "确认提交退款核验" not in result["response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("billing_text, ledger_state, expected_status", [
    ("两笔都已入账。", "available", "success"),
    ("", "available", "partial"),
    ("已核实扣款 999 元。", "error", "partial"),
    ("两笔都已结算。", "missing", "partial"),
])
async def test_cross_domain_chat_preserves_verified_ledger(
        services, sandbox, monkeypatch, billing_text, ledger_state, expected_status):
    _, orch, model, http = services
    store, owner, _ = sandbox
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools
    from agents.tools import build_shared_rag_tools

    error = sqlite3.OperationalError("offline test ledger unavailable") if ledger_state == "error" else None
    order = "ORD-20269999" if ledger_state == "missing" else DEMO_ORDER_ID
    read = Mock(wraps=store.order_ledger, side_effect=error)
    monkeypatch.setattr(store, "order_ledger", read)
    passage = ("401 可先检查 Token 是否过期。若签发环境不同，请切换到匹配环境后再试。"
               "403 应核对账号、租户和资源权限，500 应记录发生时间。再请有权限的同事查看服务日志。")
    evidence = SimpleNamespace(success=True, data=[{"title": "认证排障", "content": passage}])
    manager = SimpleNamespace(call=AsyncMock(return_value=evidence))
    orch.set_shared_tools({**build_sandbox_tools(store), **build_shared_rag_tools(manager)})

    async def reply(**kwargs):
        tools = {tool["name"] for tool in kwargs.get("tools", [])}
        if "inspect_request_context" in tools:
            return text_response("")
        if ORDER_LOOKUP not in tools:
            if not isinstance(kwargs["messages"][-1]["content"], list):
                return SimpleNamespace(content=[{"type": "tool_use", "id": "docs",
                                                 "name": "search_knowledge_base", "input": {"query": "401 排障"}}])
            return text_response("检查 Token。第二笔已结算。两次都成功了。订单已经扣了 888 元。Payment: $777.")
        if isinstance(kwargs["messages"][-1]["content"], list):
            return text_response(billing_text)
        return SimpleNamespace(content=[{
            "type": "tool_use", "id": "ledger", "name": ORDER_LOOKUP,
            "input": {"order_id": order},
        }])

    model.messages.create.side_effect = reply
    message = f"登录时报 401，导出报 403，同时订单 {order} 疑似重复扣款，请分别说明如何处理"
    payload = body(message)
    response = await http.post("/chat", json=payload, headers=owner)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == expected_status
    assert ORDER_LOOKUP in result["tools_used"]
    read.assert_called_once_with(DEMO_USER_ID, order)
    assert "401 可先检查 Token 是否过期" in result["response"]
    assert "请切换到匹配环境后再试" in result["response"]
    assert "403 应核对账号、租户和资源权限" in result["response"]
    assert "500" not in result["response"] and "记录发生时间" not in result["response"]
    assert "查看服务日志" not in result["response"]
    assert all(amount not in result["response"] for amount in ("888 元", "$777", "999 元"))
    assert "第二笔已结算" not in result["response"] and "两次都成功了" not in result["response"]
    if ledger_state != "available":
        assert ("暂时无法核实" if ledger_state == "error" else "未找到当前账号") in result["response"]
        assert "CHG-DEMO" not in result["response"]
    else:
        assert "CHG-DEMO-01：199.00 元，已入账" in result["response"]
        assert "CHG-DEMO-02：199.00 元，预授权冻结（未入账）" in result["response"]
    assert "两笔都已入账" not in result["response"]
    assert all("tools" in call.kwargs for call in model.messages.create.await_args_list)
    assert (await http.post("/chat", json=payload, headers=owner)).json() == result
    assert sandbox_review_ids(store) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("intent, general_reply, expected_status", [
    (IntentCategory.QUERY, "会员积分在订单完成后 24 小时到账。", "success"),
    (IntentCategory.PAYMENT_ISSUE, "会员积分在订单完成后 24 小时到账。", "success"),
    (IntentCategory.QUERY, "会员积分在订单完成后 24 小时到账。\n第二笔已结算 999 元。", "success"),
    (IntentCategory.QUERY, "会员积分在订单完成后 24 小时到账。第二笔已结算 999 元。", "partial"),
])
async def test_general_and_billing_chat_keep_independent_answer(services, sandbox, intent, general_reply, expected_status):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    orch.set_shared_tools(build_sandbox_tools(store))
    orch.recognize_intent.side_effect = None
    orch.recognize_intent.return_value = IntentResult(
        intent, .95, UrgencyLevel.LOW, intent.value, {"order_id": [DEMO_ORDER_ID]}, "test", 0,
    )
    general_questions = []

    async def reply(**kwargs):
        tools = {tool["name"] for tool in kwargs["tools"]}
        current = kwargs["messages"][-1]["content"]
        if ORDER_LOOKUP in tools:
            if isinstance(current, list):
                return text_response("两笔流水已核对。")
            return SimpleNamespace(content=[{"type": "tool_use", "id": "ledger", "name": ORDER_LOOKUP,
                                             "input": {"order_id": DEMO_ORDER_ID}}])
        general_questions.append(current.rsplit("[用户原始请求]\n", 1)[-1])
        return text_response(general_reply)

    model.messages.create.side_effect = reply
    payload = body(f"会员积分什么时候到账？顺便核对订单 {DEMO_ORDER_ID} 的两条流水。")
    response = await http.post("/chat", json=payload, headers=owner)
    assert response.status_code == 200
    result = response.json()
    assert set(result["agent_types"]) == {"general", "billing"}
    assert result["status"] == expected_status
    assert general_questions == ["会员积分什么时候到账？"]
    answer = result["response"]
    assert ("会员积分在订单完成后 24 小时到账" in answer) == (expected_status == "success")
    assert "排查资料" not in answer and "999 元" not in answer and "第二笔已结算" not in answer
    assert "CHG-DEMO-01：199.00 元，已入账" in answer
    assert "CHG-DEMO-02：199.00 元，预授权冻结（未入账）" in answer
    assert (await http.post("/chat", json=payload, headers=owner)).json() == result


@pytest.mark.asyncio
@pytest.mark.parametrize("technical_request, wants_diagnostics", [
    ("桥架控制器报错，怎么恢复？", True),
    ("桥架控制器报错 HTTP 403，不用排查故障。", False),
    ("", False),
])
async def test_general_agent_ledger_preserves_requested_diagnostics(services, sandbox, technical_request, wants_diagnostics):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools
    from agents.tools import build_shared_rag_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    orch._pool = {AgentType.GENERAL: orch._pool[AgentType.GENERAL]}
    passage = "桥架控制器报错时，先保存复位前的通道号。"
    evidence = SimpleNamespace(success=True, data=[{"title": "桥架操作卡", "content": passage}])
    manager = SimpleNamespace(search_with_rewrite=AsyncMock(return_value=evidence))
    ledger_tool = build_sandbox_tools(store)[ORDER_LOOKUP]
    orch.set_shared_tools({ORDER_LOOKUP: replace(ledger_tool, allowed_agents=("general",)),
                           **build_shared_rag_tools(manager)})
    model.messages.create.side_effect = [
        SimpleNamespace(content=[
            {"type": "tool_use", "id": "docs", "name": "search_knowledge_base", "input": {"query": "桥架控制器"}},
            {"type": "tool_use", "id": "ledger", "name": ORDER_LOOKUP, "input": {"order_id": DEMO_ORDER_ID}},
        ]),
        text_response("第二笔已经结算。"),
    ]
    payload = body(f"{technical_request}请核对订单 {DEMO_ORDER_ID} 的两条流水。")
    reply = await http.post("/chat", headers=owner, json=payload)
    assert reply.status_code == 200
    result = reply.json()
    assert result["primary_agent"] == "general" and result["status"] == "success"
    assert set(result["tools_used"]) == {"search_knowledge_base", ORDER_LOOKUP}
    answer = result["response"]
    assert "CHG-DEMO-02：199.00 元，预授权冻结（未入账）" in answer and "第二笔已经结算" not in answer
    assert (passage in answer) == wants_diagnostics
    if not wants_diagnostics:
        assert "排障" not in answer and "403" not in answer


def test_composite_diagnostics_deduplicate_shared_evidence_and_flag_uncovered_codes(sandbox):
    from agents.sandbox_tools import format_ledger_answer

    store, _, _ = sandbox
    order = DEMO_ORDER_ID
    ledger = {order: {"success": True, **store.order_ledger(DEMO_USER_ID, order)}}
    req = SimpleNamespace(message=f"登录报 401、导出报 403、通知报 599，核对订单 {order} 流水", retrieval_results={})
    passages = [{"title": "套餐价目", "content": "套餐 599 元，内部资料编号 1401。"},
                {"title": "认证与权限", "content": "401 核对签名，403 核对访问范围。\n## HTTP 599"}]
    answer, complete = format_ledger_answer(req, ledger, supporting_searches=[{"result": {"results": passages}}])
    assert not complete and "599 排障建议" in answer and "补充完整错误信息" in answer
    assert answer.count("核对访问范围") == 1 and "套餐价目" not in answer
    assert "CHG-DEMO-01" in answer and "CHG-DEMO-02" in answer


@pytest.mark.parametrize("title, passage, expected, excluded", [
    ("技术可靠性排查", "HTTP 401 时先检查 Token、签名和环境。403 应核对权限，500 应记录发生时间。",
     "HTTP 401 时先检查 Token、签名和环境。", ("403", "500", "记录发生时间")),
    ("401 / 500 排查", "401 核对签名、401 核对设备时间；500 查看依赖服务。",
     "401 核对签名、401 核对设备时间；", ("500", "依赖服务")),
    ("认证排查", "401 和 403 均建议联系值班人员，检查应用配置。",
     "401 排障建议", ("403", "联系值班人员")),
    ("HTTP 401", "检查企业控制台的签名配置。",
     "检查企业控制台的签名配置。", ("403", "500")),
    ("接口操作卡", "HTTP 401。请确认 Token 是否由同一环境签发。HTTP 500。请提供发生时间。",
     "请确认 Token 是否由同一环境签发。", ("500", "请提供发生时间")),
    ("接口操作卡", "## HTTP 401\n请核对签发环境。\n## HTTP 500\n请提供发生时间。",
     "请核对签发环境。", ("500", "请提供发生时间")),
    ("接口操作卡", "## HTTP 401\n## HTTP 500\n请提供发生时间。",
     "401 排障建议", ("500", "请提供发生时间")),
    ("接口操作卡", "HTTP 401 Unauthorized",
     "401 排障建议", ("Unauthorized",)),
    ("接口操作卡", "HTTP 401. Verify the token issuer. HTTP 500. Inspect the server logs.",
     "Verify the token issuer.", ("500", "Inspect the server logs")),
])
def test_composite_diagnostics_cite_only_requested_code(sandbox, title, passage, expected, excluded):
    from agents.sandbox_tools import format_ledger_answer

    store, _, _ = sandbox
    order = DEMO_ORDER_ID
    ledger = {order: {"success": True, **store.order_ledger(DEMO_USER_ID, order)}}
    req = SimpleNamespace(message=f"登录报 401，请排查并核对订单 {order} 的流水", retrieval_results={})
    searches = [{"result": {"results": [{"title": title, "content": passage}]}}]
    answer, complete = format_ledger_answer(req, ledger, supporting_searches=searches)
    assert complete and expected in answer
    assert all(text not in answer for text in excluded)
    assert "CHG-DEMO-01" in answer and "CHG-DEMO-02" in answer


@pytest.mark.parametrize("strategy", ["legacy", "markdown-v1"])
@pytest.mark.parametrize("with_steps", [True, False])
def test_composite_diagnostics_respects_markdown_sections(sandbox, strategy, with_steps):
    from agents.sandbox_tools import format_ledger_answer
    from tooling.knowledge_chunks import chunk_text

    store, _, _ = sandbox
    order = DEMO_ORDER_ID
    ledger = {order: {"success": True, **store.order_ledger(DEMO_USER_ID, order)}}
    req = SimpleNamespace(message=f"导出接口返回 HTTP 429，请排查并核对订单 {order} 的流水。", retrieval_results={})
    source = "## HTTP 429？请求频率限制\n### 恢复步骤\n"
    if with_steps:
        source += "按响应头 Retry-After 的秒数等待，随后重试。\n"
    source += "## HTTP 500\n### 服务器排查\n记录服务端日志。"
    passages = [{"title": "导出服务操作卡", "content": chunk} for chunk in chunk_text(source, strategy=strategy)]
    answer, complete = format_ledger_answer(req, ledger, supporting_searches=[{"result": {"results": passages}}])
    assert complete == with_steps
    assert ("按响应头 Retry-After 的秒数等待" in answer) == with_steps
    assert ("补充完整错误信息" in answer) != with_steps
    assert "500" not in answer and "记录服务端日志" not in answer
    assert "CHG-DEMO-01" in answer and "CHG-DEMO-02" in answer


@pytest.mark.parametrize("new_issue, has_login_passage", [
    ("无法登录，请帮我恢复登录", True),
    ("登录报 401，请帮我恢复登录", True),
    ("登录不上，帮我看下", False),
])
def test_composite_diagnostics_ignores_closed_incident_before_new_issue(sandbox, new_issue, has_login_passage):
    from agents.sandbox_tools import format_ledger_answer

    store, _, _ = sandbox
    order = DEMO_ORDER_ID
    ledger = {order: {"success": True, **store.order_ledger(DEMO_USER_ID, order)}}
    req = SimpleNamespace(
        message=f"接口 500 已恢复，这轮只查订单 {order} 的流水。另外我现在{new_issue}。",
        retrieval_results={},
    )
    passage = "401 登录失败时，请核对登录环境和账号。"
    mixed = passage + "500 应记录发生时间。再请同事查看服务日志。"
    hits = [{"title": "会员积分", "content": "订单确认完成后 48 小时发放积分，登录会员中心后可查看。"}]
    if has_login_passage:
        hits.append({"title": "登录排障", "content": mixed})
    searches = [{"result": {"results": hits}}]
    answer, complete = format_ledger_answer(req, ledger, supporting_searches=searches)
    assert complete == has_login_passage
    assert (passage in answer) == has_login_passage
    assert ("缺少可引用的排查资料" in answer) != has_login_passage
    assert all(unrelated not in answer for unrelated in ("500", "查看服务日志", "会员积分", "发放积分"))
    assert "CHG-DEMO-01" in answer and "CHG-DEMO-02" in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("symptom, ask", [("无法登录", "请帮我恢复登录"), ("登录不上", "帮我看下")])
async def test_new_login_incident_retrieves_evidence_before_merging_ledger(services, sandbox, symptom, ask):
    from agents.sandbox_tools import ORDER_LOOKUP, build_sandbox_tools
    from agents.tools import build_shared_rag_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    passage = "401 登录失败时，请核对签发环境和账号。500 应记录发生时间。"
    evidence = SimpleNamespace(success=True, data=[{"title": "登录排障", "content": passage}])
    manager = SimpleNamespace(call=AsyncMock(return_value=evidence))
    orch.set_shared_tools({**build_sandbox_tools(store), **build_shared_rag_tools(manager)})

    async def reply(**kwargs):
        current = kwargs["messages"][-1]["content"]
        if isinstance(current, list):
            return text_response("已完成核对。")
        tools = {tool["name"] for tool in kwargs["tools"]}
        if ORDER_LOOKUP in tools:
            assert DEMO_ORDER_ID in current
            tool, args = ORDER_LOOKUP, {"order_id": DEMO_ORDER_ID}
        else:
            assert symptom in current and "500" not in current
            role_packet = next(item["content"] for item in kwargs["messages"] if "[角色输入契约]" in item["content"])
            assert '"error_codes": []' in role_packet and "500" not in role_packet
            assert kwargs.get("tool_choice") == {"type": "tool", "name": "search_knowledge_base"}
            tool, args = "search_knowledge_base", {"query": "恢复登录", "top_k": 3}
        return SimpleNamespace(content=[{"type": "tool_use", "id": tool, "name": tool, "input": args}])

    model.messages.create.side_effect = reply
    message = (f"接口 500 已恢复，这轮只查订单 {DEMO_ORDER_ID} 的流水。"
               f"另外我现在{symptom}，{ask}。")
    response = await http.post("/chat", json=body(message), headers=owner)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "success" and set(result["agent_types"]) == {"technical", "billing"}
    manager.call.assert_awaited_once_with("knowledge_search", {"query": "恢复登录", "top_k": 3})
    assert "请核对签发环境和账号" in result["response"] and "500" not in result["response"]
    assert "CHG-DEMO-01" in result["response"] and "CHG-DEMO-02" in result["response"]


@pytest.mark.asyncio
async def test_composite_charge_report_without_order_asks_for_id(services, sandbox):
    from agents.sandbox_tools import build_sandbox_tools, requests_order_ledger

    _, orch, model, http = services
    store, owner, _ = sandbox
    orch.set_shared_tools(build_sandbox_tools(store))
    model.messages.create.return_value = text_response("第二笔已经结算。")
    reply = await http.post("/chat", headers=owner, json=body("登录时报 401，同时疑似重复扣款"))
    assert reply.status_code == 200
    result = reply.json()
    assert result["status"] == "partial"
    assert "请提供完整的沙盒订单号" in result["response"] and "401" in result["response"]
    assert "第二笔已经结算" not in result["response"]
    assert not requests_order_ledger("如果被重复扣款，处理流程是什么？")


@pytest.mark.asyncio
async def test_cross_domain_billing_branch_interruption_cannot_publish_order_claim(services, sandbox, monkeypatch):
    from agents.sandbox_tools import build_sandbox_tools

    _, orch, model, http = services
    store, owner, _ = sandbox
    orch.set_shared_tools(build_sandbox_tools(store))
    execute = orch._execute

    async def interrupt_billing(req, role):
        if role == AgentType.BILLING:
            raise TimeoutError("billing worker interrupted before its tool call")
        return await execute(req, role)

    monkeypatch.setattr(orch, "_execute", interrupt_billing)
    model.messages.create.return_value = text_response("检查登录令牌。第二笔已结算。")
    payload = body(f"登录报 401，同时请核对 {DEMO_ORDER_ID} 两条流水是不是都入账了")
    response = await http.post("/chat", json=payload, headers=owner)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "partial"
    assert "401 排障建议" in result["response"] and "暂时无法核实" in result["response"]
    assert "第二笔已结算" not in result["response"]


@pytest.mark.asyncio
async def test_parallel_branches_reserve_same_write_once(services):
    _, orch, model, http = services
    attempted = []

    async def write(req, args):
        attempted.append(args["case_id"])
        await asyncio.sleep(.01)
        return {"success": True}

    orch.set_shared_tools({"write_case": AgentToolSpec(
        "write_case", "test operation",
        {"type": "object", "properties": {"case_id": {"type": "string"}}, "required": ["case_id"]},
        write, retry_safe=False,
    )})

    async def reply(**kwargs):
        if not kwargs.get("tools") or isinstance(kwargs["messages"][-1]["content"], list):
            return text_response("已处理该分支。")
        return SimpleNamespace(content=[{
            "type": "tool_use", "id": "write", "name": "write_case", "input": {"case_id": "same"},
        }])

    model.messages.create.side_effect = reply
    response = await http.post("/chat", json=body("登录报 401，同时这笔订单重复扣款，分别处理"))
    assert response.status_code == 200
    trace = orch.get_tool_trace(response.json()["request_id"])
    writes = [call for call in trace["tool_calls"] if call["tool_name"] == "write_case"]
    assert len(writes) == 2
    assert sum(call["result_success"] is True for call in writes) == 1
    assert attempted == ["same"]


@pytest.mark.asyncio
async def test_chat_stream_observes_actual_billing_steps_and_can_replay_via_json(services, sandbox, monkeypatch):
    memory, _, model, http = services
    _, owner, _ = sandbox
    monkeypatch.setattr(api, "_tool_manager", SimpleNamespace())
    monkeypatch.setattr(api, "_mcp_client", None)
    monkeypatch.setattr(api, "_eval_orchestrator", None)
    api._refresh_agent_tools()
    tool = "query_sandbox_order_ledger"
    model.messages.create.side_effect = [
        SimpleNamespace(content=[{
            "type": "tool_use", "id": "read", "name": tool, "input": {"order_id": DEMO_ORDER_ID},
        }]),
        text_response(),
    ]
    payload = body(f"请核对 {DEMO_ORDER_ID} 的扣款")
    assert (await http.post("/chat/stream", json=payload)).status_code == 401
    result = await http.post("/chat/stream", json=payload, headers=owner)
    assert result.headers["content-type"].startswith("text/event-stream")
    assert result.headers["x-accel-buffering"] == "no"
    events = stream_events(result.text)
    assert [data["step"] for kind, data in events if kind == "stage"] == [
        "lease_acquired", "intent_recognized", "agent_routing", "tool_call", "committing",
    ]
    assert events[-3][1] == {"step": "tool_call", "tool": tool, "agent": "billing"}
    final_kind, final = events[-1]
    assert final_kind == "final" and final["tools_used"] == [tool]
    assert "agent_execution" in final["performance"]["stages_ms"]
    assert (await http.post("/chat", json=payload, headers=owner)).json() == final
    assert model.messages.create.await_count == 2
    assert len(await memory.get_history(DEMO_USER_ID, payload["conv_id"])) == 2
    conflict = await http.post("/chat/stream", json={**payload, "message": "不同问题"}, headers=owner)
    assert stream_events(conflict.text)[-1][1]["status"] == 409


@pytest.mark.asyncio
async def test_chat_stream_disconnect_during_sandbox_commit_replays_one_turn(services, sandbox, monkeypatch):
    memory, _, _, http = services
    store, owner, _ = sandbox
    payload = body(f"确认提交退款核验 {DEMO_ORDER_ID}")
    disconnected, resuming = asyncio.Event(), asyncio.Event()
    original_commit = memory.commit_turn
    commit_started = asyncio.Event()
    sent = []

    async def paused_commit(*args, **kwargs):
        commit_started.set()
        await resuming.wait()
        return await original_commit(*args, **kwargs)

    monkeypatch.setattr(memory, "commit_turn", paused_commit)
    inbound = asyncio.Queue()
    inbound.put_nowait({"type": "http.request", "body": json.dumps(payload).encode()})

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and b'"step": "committing"' in message.get("body", b""):
            inbound.put_nowait({"type": "http.disconnect"})
            disconnected.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/chat/stream", "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"authorization", owner["Authorization"].encode())],
    }
    connection = asyncio.create_task(api.app(scope, inbound.get, send))
    retry = None
    try:
        await asyncio.wait_for(disconnected.wait(), 2)
        await asyncio.wait_for(commit_started.wait(), 2)
        await asyncio.wait_for(connection, 2)
        assert not any(b"event: final" in message.get("body", b"") for message in sent)
        review_id, = sandbox_review_ids(store)
        assert await memory.get_history(DEMO_USER_ID, payload["conv_id"]) == []
        retry = asyncio.create_task(http.post("/chat/stream", json=payload, headers=owner))
        resuming.set()
        events = stream_events((await asyncio.wait_for(retry, 2)).text)
        assert [data["step"] for kind, data in events if kind == "stage"] == ["lease_acquired", "replayed"]
        assert events[-1][0] == "final" and review_id in events[-1][1]["response"]
        assert sandbox_review_ids(store) == [review_id]
        assert len(await memory.get_history(DEMO_USER_ID, payload["conv_id"])) == 2
    finally:
        resuming.set()
        await asyncio.gather(connection, retry or connection, *api._stream_turns, return_exceptions=True)


@pytest.mark.asyncio
async def test_chat_reports_stage_timings_and_provider_usage_without_changing_replay(services):
    memory, orch, client, http = services
    client.messages.create.return_value = SimpleNamespace(content=[{"type":"text", "text":"回复完成"}],
        stop_reason="end_turn", usage=SimpleNamespace(input_tokens=15, output_tokens=8))
    first = await http.post("/chat", json=body())
    perf = first.json()["performance"]
    assert {"memory_read", "intent", "agent_execution"} <= set(perf["stages_ms"])
    assert perf["llm"]["calls"] == 1 and perf["llm"]["output_tokens"] == 8
    assert first.json() == (await http.post("/chat", json=body())).json()


@pytest.mark.asyncio
async def test_failed_turn_can_retry_after_recovery_without_duplicate_history(services):
    memory, orch, model, http = services
    model.messages.create.side_effect = RuntimeError("provider down")
    first = await http.post("/chat", json=body())
    assert first.status_code == 503
    assert first.json()["status"] == "failed" and first.json()["retryable"]
    assert await memory._redis.llen(memory._wm_key("u", "c")) == 0
    assert not await memory._redis.exists(memory._state_key("u", "c"))
    assert (await http.post("/chat", json=body("另一条消息"))).status_code == 409
    model.messages.create.side_effect = None
    recovered = await http.post("/chat", json=body())
    repeat = await http.post("/chat", json=body())
    assert recovered.status_code == repeat.status_code == 200
    assert recovered.json() == repeat.json()
    assert recovered.json()["status"] == "success"
    assert model.messages.create.await_count == 3  # 两次失败尝试 + 一次成功
    assert await memory._redis.llen(memory._wm_key("u", "c")) == 2
    assert await memory.get_trace(recovered.json()["request_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("text,stop,status,http_status", [
    ("", "end_turn", "failed", 503),
    ("退款需要先", "max_tokens", "partial", 200),
])
async def test_empty_and_truncated_answers_are_not_recorded_as_complete(services, text, stop, status, http_status):
    memory, orch, model, http = services
    model.messages.create.return_value = text_response(text, stop)
    response = await http.post("/chat", json=body())
    assert response.status_code == http_status and response.json()["status"] == status
    assert orch._pool[AgentType.BILLING][0].stats.success == 0
    if status == "partial":
        repeat = await http.post("/chat", json=body())
        assert repeat.json() == response.json()
        assert model.messages.create.await_count == 1


@pytest.mark.asyncio
async def test_unsafe_tool_is_recorded_before_execution_and_not_replayed(services):
    memory, orch, model, http = services
    writes = []

    async def write(req, args):
        marker = await memory.get_turn_receipt("u", "c", "one")
        assert marker["response"]["error_code"] == "tool_outcome_unknown"
        assert not marker["response"]["retryable"]
        writes.append(args)
        return {"success": True}

    orch.set_shared_tools({"write": AgentToolSpec("write", "test", {"type": "object"}, write, retry_safe=False)})
    model.messages.create.side_effect = [
        SimpleNamespace(content=[{"type": "tool_use", "id": "w", "name": "write", "input": {}}]),
        RuntimeError("lost model response"), RuntimeError("fallback down"),
    ]
    first = await http.post("/chat", json=body())
    assert first.status_code == 503 and not first.json()["retryable"]
    model.messages.create.side_effect = None
    repeat = await http.post("/chat", json=body())
    assert repeat.json() == first.json()
    assert len(writes) == 1 and model.messages.create.await_count == 2


@pytest.mark.asyncio
async def test_repeated_write_within_one_model_tool_loop_executes_once(services):
    memory, orch, model, http = services
    write = AsyncMock(return_value={"success": True})
    orch.set_shared_tools({"write": AgentToolSpec("write", "test", {"type": "object"}, write, retry_safe=False)})
    model.messages.create.side_effect = [
        SimpleNamespace(content=[{"type": "tool_use", "id": "w1", "name": "write", "input": {}}]),
        SimpleNamespace(content=[{"type": "tool_use", "id": "w2", "name": "write", "input": {}}]),
        text_response("已处理"),
    ]
    response = await http.post("/chat", json=body())
    assert response.status_code == 200 and write.await_count == 1
    trace = await memory.get_trace(response.json()["request_id"])
    assert trace["tool_calls"][1]["success"] is False


@pytest.mark.asyncio
async def test_unsafe_tool_timeout_preserves_non_replayable_receipt(services, monkeypatch):
    memory, orch, model, http = services
    calls = 0

    async def generate(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SimpleNamespace(content=[{"type": "tool_use", "id": "w", "name": "write", "input": {}}])
        await asyncio.Event().wait()

    write = AsyncMock(return_value={"success": True})
    orch.set_shared_tools({"write": AgentToolSpec("write", "test", {"type": "object"}, write, retry_safe=False)})
    model.messages.create.side_effect = generate
    original_timeout = asyncio.timeout
    monkeypatch.setattr(api.asyncio, "timeout", lambda seconds: original_timeout(.2))
    first = await http.post("/chat", json=body())
    assert first.status_code == 504
    repeat = await http.post("/chat", json=body())
    assert repeat.status_code == 503 and not repeat.json()["retryable"]
    assert write.await_count == 1 and calls == 2
    assert await memory._redis.llen(memory._wm_key("u", "c")) == 0


@pytest.mark.asyncio
async def test_concurrent_retries_execute_once_and_bind_authenticated_identity(services, monkeypatch):
    memory, orch, model, http = services
    token = "test-token-with-at-least-24-characters"
    monkeypatch.setenv("ZHIYING_API_TOKENS", json.dumps({token: {"user_id": "real", "role": "user"}}))
    headers = {"Authorization": "Bearer " + token}
    first, second = await asyncio.gather(*(http.post("/chat", json=body(), headers=headers) for _ in range(2)))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and model.messages.create.await_count == 1
    assert await memory._redis.llen(memory._wm_key("real", "c")) == 2
    assert not await memory._redis.exists(memory._wm_key("u", "c"))
    assert (await http.get("/monitor", headers=headers)).status_code == 403
    assert (await http.post("/chat", json=body())).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(("switch_message", "next_order"), [
    ("另一笔订单 #67890", "67890"),
    ("改查 ORD-20261023 的流水", "ORD-20261023"),
])
async def test_slots_survive_turns_but_reset_for_another_order_or_conversation(services, switch_message, next_order):
    memory, orch, model, http = services
    await http.post("/chat", json=body("订单号 #12345，昨天支付99元", "first"))
    second = await http.post("/chat", json=body("退款多久到？", "second"))
    assert second.json()["entities"]["order_id"] == ["12345"]
    assert second.json()["entities"]["amount"] == ["99元"]
    assert second.json()["entities"]["date"] == ["昨天"]
    third = await http.post("/chat", json=body(switch_message, "third"))
    assert third.json()["entities"]["order_id"] == [next_order]
    assert not third.json()["entities"]["amount"] and not third.json()["entities"]["date"]
    other = await http.post("/chat", json=body("退款多久到？", "fourth", "other"))
    assert not other.json()["entities"]["order_id"]
    state = json.loads(await memory._redis.get(memory._state_key("u", "c")))
    assert state["sources"]["order_id"] == third.json()["request_id"]


@pytest.mark.asyncio
async def test_dialog_evaluation_uses_same_slot_merge_as_chat(services):
    memory, orch, model, http = services
    orch._intent_recognizer = SimpleNamespace(recognize=orch.recognize_intent)
    evaluator = EndToEndEvaluator.__new__(EndToEndEvaluator)
    evaluator._orchestrator = orch
    evaluator._judge = SimpleNamespace(judge=AsyncMock(return_value=QualityScores(1, 1, 1, 1)))
    results = await evaluator._evaluate_dialog_case({
        "turns": ["订单号 #12345，昨天支付99元", "退款多久到？"],
        "expected_entities": {"order_id": ["12345"], "amount": ["99元"]},
    }, 0)
    assert results[-1].passed and results[-1].metadata["deterministic_checks"]["entities"]
    assert results[-1].metadata["entities"]["date"] == ["昨天"]


def raw_message(index):
    return json.dumps({"role": "user", "content": f"old-{index}",
                       "ts": datetime.now().isoformat(), "metadata": {}})


@pytest.mark.asyncio
async def test_failed_episodic_archive_is_retried_after_trimming(services):
    memory, *_ = services
    summarize = AsyncMock(return_value=text_response("本次归档摘要"))
    memory._client = SimpleNamespace(messages=SimpleNamespace(create=summarize))
    memory._model = "fake"
    upsert = Mock(side_effect=[RuntimeError("Chroma unavailable"), None])
    memory._episodic = SimpleNamespace(upsert=upsert)
    memory.update_profile = AsyncMock()
    key = memory._wm_key("u", "c")
    await memory._redis.rpush(key, *(raw_message(i) for i in reversed(range(15))))

    await memory.maintain("u", "c")
    assert await memory._redis.llen(key) == 5
    assert await memory._redis.get(memory._summary_key("u", "c")) == "本次归档摘要"
    upsert.assert_called_once()

    # Simulate another worker handling the next maintenance after the original exits.
    restarted = MemoryManager.__new__(MemoryManager)
    restarted._redis = memory._redis
    restarted._episodic = memory._episodic
    restarted.update_profile = AsyncMock()
    await restarted.maintain("u", "c")
    assert upsert.call_count == 2
    first, retry = (call.kwargs for call in upsert.call_args_list)
    assert retry["ids"] == first["ids"]
    assert retry["documents"] == ["本次归档摘要"]
    assert retry["metadatas"][0]["full_text"] == "\n".join(f"user: old-{i}" for i in range(10))
    summarize.assert_awaited_once()
    await restarted.maintain("u", "c")
    assert upsert.call_count == 2


@pytest.mark.asyncio
async def test_episodic_archive_survives_lost_compression_commit_response(services, monkeypatch):
    memory, *_ = services
    summarize = AsyncMock(return_value=text_response("已提交的摘要"))
    memory._client = SimpleNamespace(messages=SimpleNamespace(create=summarize))
    memory._model = "fake"
    memory._episodic = SimpleNamespace(upsert=Mock())
    memory.update_profile = AsyncMock()
    key = memory._wm_key("u", "c")
    await memory._redis.rpush(key, *(raw_message(i) for i in reversed(range(15))))
    pipeline = type(memory._redis.pipeline())
    original_execute = pipeline.execute

    async def lose_commit_response(pipe, *args, **kwargs):
        is_watched_commit = pipe.watching
        result = await original_execute(pipe, *args, **kwargs)
        if is_watched_commit:
            raise RedisConnectionError("lost EXEC response after commit")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "execute", lose_commit_response)
        with pytest.raises(RedisConnectionError, match="lost EXEC response"):
            await memory.maintain("u", "c")
    assert await memory._redis.llen(key) == 5
    memory._episodic.upsert.assert_not_called()

    await memory.maintain("u", "c")
    memory._episodic.upsert.assert_called_once()
    assert memory._episodic.upsert.call_args.kwargs["documents"] == ["已提交的摘要"]
    summarize.assert_awaited_once()


@pytest.mark.asyncio
async def test_episodic_archive_can_replay_after_cancellation_before_ack(services, monkeypatch):
    memory, *_ = services
    memory._client = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(
        return_value=text_response("已写入的摘要"))))
    memory._model = "fake"
    memory.update_profile = AsyncMock()
    stored_documents = {}

    def upsert(*, ids, documents, metadatas):
        stored_documents[ids[0]] = documents[0]

    memory._episodic = SimpleNamespace(upsert=Mock(side_effect=upsert))
    await memory._redis.rpush(memory._wm_key("u", "c"),
                             *(raw_message(i) for i in reversed(range(15))))
    before_ack = asyncio.Event()
    original_lrem = memory._redis.lrem

    async def block_ack(*args):
        before_ack.set()
        await asyncio.Future()

    monkeypatch.setattr(memory._redis, "lrem", block_ack)
    first = asyncio.create_task(memory.maintain("u", "c"))
    try:
        await asyncio.wait_for(before_ack.wait(), 1)
        assert list(stored_documents.values()) == ["已写入的摘要"]
        # A competing maintenance cannot replay while the first writer owns the archive lease.
        await memory.maintain("u", "c")
        memory._episodic.upsert.assert_called_once()
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        monkeypatch.setattr(memory._redis, "lrem", original_lrem)

    await memory.maintain("u", "c")
    assert memory._episodic.upsert.call_count == 2
    assert list(stored_documents.values()) == ["已写入的摘要"]
    await memory.maintain("u", "c")
    assert memory._episodic.upsert.call_count == 2


@pytest.mark.asyncio
async def test_background_compression_does_not_block_chat_or_drop_new_messages(services):
    memory, orch, model, http = services
    started, finish = asyncio.Event(), asyncio.Event()

    async def summarize(**kwargs):
        started.set()
        await finish.wait()
        return text_response("有效摘要")

    memory._client = SimpleNamespace(messages=SimpleNamespace(create=summarize))
    memory._model = "fake"
    memory._merge_summary = AsyncMock(return_value="有效摘要")
    memory._store_episodic = AsyncMock()
    memory.update_profile = AsyncMock()
    key = memory._wm_key("u", "c")
    await memory._redis.rpush(key, *(raw_message(i) for i in reversed(range(25))))
    maintain = asyncio.create_task(memory.maintain("u", "c"))
    try:
        await asyncio.wait_for(started.wait(), 1)
        response = await asyncio.wait_for(http.post("/chat", json=body()), 1)
        assert response.status_code == 200 and not maintain.done()
        finish.set()
        await maintain
        rows = [json.loads(row) for row in await memory._redis.lrange(key, 0, -1)]
        assert len(rows) == 7 and rows[0]["role"] == "assistant" and rows[1]["content"] == "退款规则"
        assert await memory._redis.get(memory._summary_key("u", "c")) == "有效摘要"
        memory._store_episodic.assert_awaited_once()
    finally:
        finish.set()
        await asyncio.gather(maintain, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_compression_commits_only_one_snapshot(services):
    memory, *_ = services
    count = 0
    started, finish = asyncio.Event(), asyncio.Event()

    async def summarize(**kwargs):
        nonlocal count
        count += 1
        attempt = count
        if attempt == 2:
            started.set()
        await finish.wait()
        return text_response(f"快照摘要 {attempt}")

    memory._client = SimpleNamespace(messages=SimpleNamespace(create=summarize))
    memory._model = "fake"
    memory._store_episodic = AsyncMock()
    key = memory._wm_key("u", "c")
    await memory._redis.rpush(key, *(raw_message(i) for i in reversed(range(25))))
    tasks = [asyncio.create_task(memory._compress("u", "c")) for _ in range(2)]
    try:
        await asyncio.wait_for(started.wait(), 1)
        finish.set()
        await asyncio.gather(*tasks)
        assert await memory._redis.llen(key) == 5
        memory._store_episodic.assert_awaited_once()
        committed_summary = await memory._redis.get(memory._summary_key("u", "c"))
        assert committed_summary in {"快照摘要 1", "快照摘要 2"}
        assert memory._store_episodic.await_args.args[-1] == committed_summary
    finally:
        finish.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_http_timing_includes_memory_commit_and_metrics_work_without_extra_port(services, monkeypatch):
    memory, orch, model, http = services
    registry = CollectorRegistry()
    monitor = PerformanceMonitor(orch, SimpleNamespace(), registry=registry)
    monkeypatch.setattr(api, "_monitor", monitor)
    original_commit = memory.commit_turn
    commit_delay_ms = 0.0

    async def delayed_commit(*args, **kwargs):
        nonlocal commit_delay_ms
        started = time.monotonic()
        await asyncio.sleep(.05)
        commit_delay_ms = (time.monotonic() - started) * 1000
        return await original_commit(*args, **kwargs)

    monkeypatch.setattr(memory, "commit_turn", delayed_commit)
    response = await http.post("/chat", json=body())
    total = float(response.headers["Server-Timing"].split("=")[1])
    assert commit_delay_ms > 0
    assert total >= response.json()["latency_ms"] + commit_delay_ms - .2
    samples = [s for metric in registry.collect() for s in metric.samples]
    assert next(s.value for s in samples if s.name == "requests_total") == 1
    assert next(s.value for s in samples if s.name == "chat_latency_ms_count") == 1
    histogram = monitor._prom["agent_latency_ms"].labels(agent="bucket-check")
    histogram.observe(3000)
    assert next(s.value for s in histogram.collect()[0].samples
                if s.name.endswith("_bucket") and s.labels["le"] == "3000.0") == 1

@pytest.mark.asyncio
async def test_batch4_http_chat_fixture_receipt_and_current_order(services, tmp_path):
    """scope=http_chat_fixture: real route/transactions, fixture model and fake Redis."""
    memory, orch, model, http = services
    responses=[]
    for index, message in enumerate(['订单号 #11111，支付99元', '改为订单号 #22222', '这笔订单还缺什么资料']):
        payload=body(message, f'batch4-{index}', 'batch4')
        first=await http.post('/chat',json=payload)
        assert first.status_code == 200
        calls=model.messages.create.await_count
        retry=await http.post('/chat',json=payload)
        assert retry.json() == first.json()
        assert model.messages.create.await_count == calls
        responses.append(first.json())
    assert responses[2]['entities']['order_id'] == ['22222']
    assert not responses[2]['entities']['amount']
    other=await http.post('/chat',json={**body('这笔订单还缺什么资料','isolated','batch4'),'user_id':'another-user'})
    assert not other.json()['entities']['order_id']
    assert model.messages.create.await_args.kwargs['messages'][-1]['content']
    from pathlib import Path
    from uuid import uuid4
    destination=tmp_path/'http_chat_fixture'/uuid4().hex
    destination.mkdir(parents=True)
    (destination/'report.json').write_text(json.dumps({'scope':'http_chat_fixture','mode':'fixture', 'status':'completed', 'checks':{'receipt_retries':3,'current_order':'22222','user_isolation':True},'requests':[r['request_id'] for r in responses]},ensure_ascii=False),encoding='utf-8')

@pytest.mark.asyncio
async def test_budget_failure_keeps_retry_receipt_without_committing_history(services,monkeypatch):
    from core.request_budget import chat_budget
    memory,orch,model,http=services
    async def slow(**kwargs):await asyncio.Event().wait()
    model.messages.create.side_effect=slow
    monkeypatch.setattr(api,'chat_budget',lambda seconds:chat_budget(.01))
    payload=body('退款规则','budget-failure','budget-test')
    response=await http.post('/chat',json=payload)
    assert response.status_code==503 and response.json()['retryable']
    assert await memory._redis.llen(memory._wm_key('u','budget-test'))==0
    assert any(event['status'] in ('timeout','not_called') for event in response.json()['performance']['budget_events'])
    monkeypatch.setattr(api,'chat_budget',chat_budget)
    model.messages.create.side_effect=None
    assert (await http.post('/chat',json=payload)).status_code==200
    assert await memory._redis.llen(memory._wm_key('u','budget-test'))==2
