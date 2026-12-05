import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.agent_orchestrator import (
    AgentProfile,
    AgentResponse,
    AgentType,
    AgentOrchestrator,
    BillingAgent,
    EscalationAgent,
    GeneralAgent,
    Request,
    ResponseComposer,
    RoutingDecision,
    TechnicalAgent,
    build_shared_rag_tools,
)
from core.intent_recognizer import IntentCategory, UrgencyLevel


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

        class Messages:
            async def create(inner, **kwargs):
                self.calls.append(kwargs)
                if self.error:
                    raise self.error
                return self.response

        self.messages = Messages()


def make_request(**kwargs):
    values = {
        "message": "登录时报 401，同时这笔订单被重复扣款",
        "user_id": "u1",
        "conv_id": "c1",
        "intent": IntentCategory.TECHNICAL_LOGIN,
        "intent_group": "technical",
        "urgency": UrgencyLevel.HIGH,
        "intent_confidence": 0.92,
        "entities": {"error_code": ["401"], "amount": ["99 元"]},
    }
    values.update(kwargs)
    return Request(**values)


def test_agent_profiles_have_distinct_contracts_and_generation_config():
    assert isinstance(GeneralAgent.profile, AgentProfile)
    assert GeneralAgent.profile.role != TechnicalAgent.profile.role
    assert TechnicalAgent.profile.workflow != BillingAgent.profile.workflow
    assert TechnicalAgent.profile.temperature < GeneralAgent.profile.temperature
    assert "search_knowledge_base" in GeneralAgent.profile.tool_scope
    assert "lookup_error_code" in TechnicalAgent.profile.tool_scope
    assert "check_billing_fields" in BillingAgent.profile.tool_scope


def test_low_confidence_composite_still_routes_to_both_professional_agents():
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    orchestrator._pool = {
        AgentType.GENERAL: [GeneralAgent(FakeClient(), "test")],
        AgentType.TECHNICAL: [TechnicalAgent(FakeClient(), "test")],
        AgentType.BILLING: [BillingAgent(FakeClient(), "test")],
    }
    req = make_request(message="登录报401，而且同一订单被重复扣款了，请分别说明如何处理",
                       intent=IntentCategory.OTHER, intent_group="other", intent_confidence=.3,
                       urgency=UrgencyLevel.LOW, entities={})
    assert not orchestrator._needs_clarification(req)
    decision = orchestrator._route_decision(req)
    assert set(decision.agent_types) == {AgentType.TECHNICAL, AgentType.BILLING}
    marker = object()
    orchestrator.run_parallel = AsyncMock(return_value=marker)
    assert asyncio.run(orchestrator.run(req)) is marker
    orchestrator.run_parallel.assert_awaited_once()
    req.message = "有个问题不知道怎么办"
    assert orchestrator._needs_clarification(req)


def test_domain_agents_build_different_role_packets():
    req = make_request()
    general_packet = GeneralAgent(FakeClient(), "test-model")._build_role_packet(req)
    technical_packet = TechnicalAgent(FakeClient(), "test-model")._build_role_packet(req)
    billing_packet = BillingAgent(FakeClient(), "test-model")._build_role_packet(req)

    assert "triage_targets" in general_packet
    assert "diagnostic_fields" in technical_packet
    assert "verification_fields" in billing_packet
    assert general_packet != technical_packet != billing_packet


def test_escalation_agent_is_a_real_non_llm_handoff_node():
    client = FakeClient()
    agent = EscalationAgent(client, "test-model")

    result = asyncio.run(agent.handle(make_request(
        intent=IntentCategory.HUMAN_HANDOFF,
        urgency=UrgencyLevel.CRITICAL,
    )))

    assert result.success is True
    assert result.escalate is True
    assert "人工升级" in result.content
    assert client.calls == []


def test_handoff_recommendation_distinguishes_explicit_negation():
    agent = GeneralAgent(FakeClient(), "test-model")
    assert not agent._needs_escalation("这笔流水可以直接说明，无需转人工客服。")
    assert agent._needs_escalation("暂时无需转人工。如果仍有流水争议，请联系人工客服。")


def test_composer_fallback_preserves_primary_and_supporting_results():
    composer = ResponseComposer(FakeClient(error=RuntimeError("provider down")), "test-model")
    req = make_request()
    responses = [
        AgentResponse(AgentType.TECHNICAL, "先排查 Token 是否过期。", True),
        AgentResponse(AgentType.BILLING, "请提供两笔扣款的时间和金额。", True),
    ]

    content = asyncio.run(composer.compose(req, responses))

    assert content.startswith("先排查 Token 是否过期。")
    assert "补充说明" in content
    assert "两笔扣款" in content


def test_composer_rejects_successful_model_response_that_drops_a_branch():
    draft = SimpleNamespace(content=[{"type": "text", "text": "先检查 Token 是否过期。"}], stop_reason="end_turn")
    composer = ResponseComposer(FakeClient(response=draft), "test-model")
    responses = [
        AgentResponse(AgentType.TECHNICAL, "先检查 Token 是否过期。", True),
        AgentResponse(AgentType.BILLING, "请核对两笔流水的交易时间。", True),
    ]
    result = asyncio.run(composer.compose_result(make_request(), responses))
    assert result.status == "success"
    assert all(response.content in result.content for response in responses)


def test_composer_accepts_paraphrased_merge_that_preserves_branch_facts():
    merged = "请先排查 Token 是否过期并核对 401 认证方式；同时核对两笔扣款流水的交易时间。"
    draft = SimpleNamespace(content=[{"type": "text", "text": merged}], stop_reason="end_turn")
    composer = ResponseComposer(FakeClient(response=draft), "test-model")
    responses = [
        AgentResponse(AgentType.TECHNICAL, "先检查 Token 是否过期以及 401 认证配置。", True),
        AgentResponse(AgentType.BILLING, "请核对两笔扣款流水的交易时间。", True),
    ]
    result = asyncio.run(composer.compose_result(make_request(), responses))
    assert result.status == "success"
    assert result.content == merged


def test_declining_billing_keeps_payment_page_case_in_technical_domain():
    client = FakeClient()
    orchestrator = AgentOrchestrator(api_key="fixture", client=client)
    req = make_request(message="付款页面登录报 401，请只排查认证失败；暂不查询账单或扣款。")
    decision = orchestrator._route_decision(req)
    assert decision.agent_types == [AgentType.TECHNICAL]


@pytest.mark.parametrize("message, intent, expected", [
    ("刚才登录曾经报 401，但已经恢复了，不用排查；只帮我核对沙盒订单 ORD-20261024 的两笔流水。",
     IntentCategory.PAYMENT_ISSUE, {AgentType.BILLING}),
    ("接口 500 的事同事已处理，这轮只想问发票抬头写错怎么处理。",
     IntentCategory.INVOICE, {AgentType.BILLING}),
    ("接口 500 已恢复，但报表现在报 403，请帮我排查；同时核对订单 ORD-20261024 的两条流水。",
     IntentCategory.TECHNICAL, {AgentType.TECHNICAL, AgentType.BILLING}),
    ("接口 500 已恢复，这轮只想问发票抬头；另外现在又报 403，请帮我排查。",
     IntentCategory.INVOICE, {AgentType.TECHNICAL, AgentType.BILLING}),
    ("刚才接口报 500，已经恢复了。这轮只想问发票抬头。对了，我现在无法登录，请帮我恢复登录。",
     IntentCategory.INVOICE, {AgentType.TECHNICAL, AgentType.BILLING}),
    ("刚才接口报 500，已经恢复了。这轮只想问发票抬头。对了，我现在登录不上，帮我看下。",
     IntentCategory.INVOICE, {AgentType.TECHNICAL, AgentType.BILLING}),
    ("接口 500 已恢复，这轮只想问发票抬头。另外登录页面打不开，怎么恢复？",
     IntentCategory.INVOICE, {AgentType.TECHNICAL, AgentType.BILLING}),
    ("旧接口报 500，不用排查故障。这轮只问发票抬头。另外我现在无法登录，请帮我恢复登录。",
     IntentCategory.INVOICE, {AgentType.TECHNICAL, AgentType.BILLING}),
    ("接口 500 已恢复，这轮只想问发票抬头。另外登录失败也已经解决了。",
     IntentCategory.INVOICE, {AgentType.BILLING}),
    ("接口 500 已恢复，这轮只想问发票抬头。另外刚才登录不上的问题也已经解决了。",
     IntentCategory.INVOICE, {AgentType.BILLING}),
    ("接口报 500，不确定是否已经恢复，这轮只想问发票抬头怎么处理。",
     IntentCategory.INVOICE, {AgentType.TECHNICAL, AgentType.BILLING}),
])
def test_resolved_technical_incident_with_current_billing_scope(message, intent, expected):
    orchestrator = AgentOrchestrator(api_key="fixture", client=FakeClient())
    req = make_request(message=message, intent=intent)
    assert set(orchestrator._route_decision(req).agent_types) == expected
    assert set(orchestrator._requested_domains(req)) == expected


def test_order_ledger_terms_add_billing_agent_without_billing_intent():
    orchestrator = AgentOrchestrator(api_key="fixture", client=FakeClient())
    for message in (
        "登录报 401，请给排查步骤。同时帮我核对查不到流水的订单 ORD-20261023。",
        "登录报401，请给排查步骤。同时查订单ORD-20261023的流水。",
    ):
        req = make_request(message=message, entities={"error_code": ["401"], "order_id": ["ORD-20261023"]})
        decision = orchestrator._route_decision(req)
        assert set(decision.agent_types) == {AgentType.TECHNICAL, AgentType.BILLING}


def test_routing_decision_can_target_escalation_pool():
    # Keep this assertion close to the public data contract used by the API.
    decision = RoutingDecision(
        primary_agent=AgentType.ESCALATION,
        reason="critical request",
        confidence=1.0,
    )
    assert decision.agent_types == [AgentType.ESCALATION]
    assert not decision.multi_agent


def test_composite_request_routes_explicit_billing_signal_as_supporting_agent():
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    orchestrator._pool = {
        AgentType.GENERAL: [GeneralAgent(FakeClient(), "test")],
        AgentType.TECHNICAL: [TechnicalAgent(FakeClient(), "test")],
        AgentType.BILLING: [BillingAgent(FakeClient(), "test")],
    }

    decision = orchestrator._route_decision(make_request())

    assert decision.primary_agent is AgentType.TECHNICAL
    assert decision.supporting_agents == [AgentType.BILLING]
    assert decision.multi_agent is True


def test_agent_tool_scopes_are_real_and_isolated():
    general_tools = set(GeneralAgent(FakeClient(), "test-model").get_tools())
    technical_tools = set(TechnicalAgent(FakeClient(), "test-model").get_tools())
    billing_tools = set(BillingAgent(FakeClient(), "test-model").get_tools())
    escalation_tools = set(EscalationAgent(FakeClient(), "test-model").get_tools())

    assert general_tools == {"inspect_request_context", "suggest_required_fields"}
    assert technical_tools == {"lookup_error_code", "build_diagnostic_plan"}
    assert billing_tools == {"check_billing_fields", "compare_amounts"}
    assert escalation_tools == {"create_handoff_summary"}
    assert not general_tools & technical_tools
    assert not technical_tools & billing_tools


def test_shared_rag_tool_is_available_to_all_agents():
    class RagManager:
        async def search_with_rewrite(self, tool_name, query, top_k=5):
            return type(
                "Result",
                (),
                {"success": True, "data": [{"title": "退款政策", "content": "7 天内可退款"}], "reranked": True},
            )()

    shared = build_shared_rag_tools(RagManager())

    general = GeneralAgent(FakeClient(), "test-model")
    technical = TechnicalAgent(FakeClient(), "test-model")
    billing = BillingAgent(FakeClient(), "test-model")
    escalation = EscalationAgent(FakeClient(), "test-model")

    for agent in (general, technical, billing, escalation):
        agent.set_shared_tools(shared)
        tools = agent.get_tools()
        assert "search_knowledge_base" in tools


def test_product_error_questions_require_evidence_but_a_correction_does_not():
    client = FakeClient(response=SimpleNamespace(content=[{"type": "text", "text": "示例"}]))
    agent = TechnicalAgent(client, "test-model")
    agent.set_shared_tools(build_shared_rag_tools(None))
    for message, expects_search in [
        ("同步面板提示 ZR-81，应该先查哪个页面？", True),
        ("请依据产品文档说明归档需要哪些材料。", True),
        ("更正，刚才显示 ZR-81。", False),
        ("请问订单 ORD-20261120 到了吗？", False),
    ]:
        asyncio.run(agent.handle(make_request(message=message)))
        assert (client.calls[-1].get("tool_choice", {}).get("name") == "search_knowledge_base") == expects_search


def test_tool_input_validation_rejects_unknown_fields():
    agent = TechnicalAgent(FakeClient(), "test-model")
    spec = agent.get_tools()["lookup_error_code"]

    try:
        agent._validate_tool_input(spec, {"error_code": "401", "secret": "nope"})
    except ValueError as exc:
        assert "不允许的工具参数" in str(exc)
    else:
        raise AssertionError("unknown tool fields should be rejected")


def test_tool_use_round_trip_executes_only_whitelisted_tool():
    class ToolUseBlock:
        type = "tool_use"
        id = "toolu_1"
        name = "lookup_error_code"
        input = {"error_code": "401"}

    class TextBlock:
        type = "text"
        text = "已根据 401 错误码给出排查建议。"

    class ToolClient:
        def __init__(self):
            self.calls = []
            self.responses = [
                type("Response", (), {"content": [ToolUseBlock()]})(),
                type("Response", (), {"content": [TextBlock()]})(),
            ]

        class Messages:
            def __init__(self, owner):
                self.owner = owner

            async def create(self, **kwargs):
                self.owner.calls.append(kwargs)
                return self.owner.responses.pop(0)

        @property
        def messages(self):
            return self.Messages(self)

    client = ToolClient()
    agent = TechnicalAgent(client, "test-model")
    response = asyncio.run(agent.handle(make_request()))

    assert response.success is True
    assert response.tools_used == ["lookup_error_code"]
    assert len(response.tool_traces) == 1
    assert response.tool_traces[0]["tool_name"] == "lookup_error_code"
    assert response.tool_traces[0]["input"] == {"error_code": "401"}
    assert response.tool_traces[0]["success"] is True
    assert len(client.calls) == 2
    assert {tool["name"] for tool in client.calls[0]["tools"]} == {
        "lookup_error_code",
        "build_diagnostic_plan",
    }
    assert "tool_result" in str(client.calls[1]["messages"])


def test_concurrent_requests_keep_tool_traces_isolated():
    class ToolUseBlock:
        type = "tool_use"

        def __init__(self, code):
            self.id = f"toolu_{code}"
            self.name = "lookup_error_code"
            self.input = {"error_code": code}

    class TextBlock:
        type = "text"

        def __init__(self, text):
            self.text = text

    class ConcurrentClient:
        class Messages:
            async def create(inner, **kwargs):
                messages = kwargs["messages"]
                last_content = messages[-1]["content"]
                if isinstance(last_content, list):
                    code = "500" if "500" in str(last_content) else "401"
                    await asyncio.sleep(0)
                    return type("Response", (), {"content": [TextBlock(f"{code} 排查完成")]})()
                code = "500" if "500" in str(last_content) else "401"
                await asyncio.sleep(0.01 if code == "401" else 0)
                return type("Response", (), {"content": [ToolUseBlock(code)]})()

        def __init__(self):
            self.messages = self.Messages()

    async def run_both():
        agent = TechnicalAgent(ConcurrentClient(), "test-model")
        return await asyncio.gather(
            agent.handle(make_request(message="登录报 401", entities={"error_code": ["401"]})),
            agent.handle(make_request(message="页面报 500", entities={"error_code": ["500"]})),
        )

    first, second = asyncio.run(run_both())
    assert first.tool_traces[0]["input"] == {"error_code": "401"}
    assert second.tool_traces[0]["input"] == {"error_code": "500"}


def test_monitor_penalty_falls_back_to_general_agent():
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    general = GeneralAgent(FakeClient(), "test-model")
    technical = TechnicalAgent(FakeClient(), "test-model")
    billing = BillingAgent(FakeClient(), "test-model")
    technical.stats.monitor_penalty = 0.5
    orchestrator._pool = {
        AgentType.GENERAL: [general],
        AgentType.TECHNICAL: [technical],
        AgentType.BILLING: [billing],
    }

    decision = orchestrator._route_decision(make_request(
        message="登录报 401",
        entities={"error_code": ["401"]},
    ))

    assert decision.primary_agent is AgentType.GENERAL
    assert decision.supporting_agents == []
    assert "monitor_fallback=[technical]" in decision.reason


def test_recovery_probe_allows_only_one_request_and_recovers():
    import time
    from types import SimpleNamespace
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def reply(**kwargs):
            entered.set()
            await release.wait()
            return SimpleNamespace(content=[{'type':'text','text':'恢复成功'}])
        agent = TechnicalAgent(SimpleNamespace(messages=SimpleNamespace(create=reply)), 'test')
        agent.stats.set_penalty(.8)
        assert not agent.stats.available()
        agent.stats.retry_at = time.monotonic() - 1
        first = asyncio.create_task(agent.handle(make_request()))
        await entered.wait()
        assert not agent.stats.available()
        second = await agent.handle(make_request())
        assert not second.success
        release.set()
        assert (await first).success
        assert agent.stats.available()
        assert agent.stats.monitor_penalty == 0
        assert agent.stats.recent()[0] == 1
    asyncio.run(run())


def test_failed_probe_reopens_and_window_expires():
    import time
    from agents.agent_orchestrator import AgentStats
    stats = AgentStats()
    stats.set_penalty(.8)
    stats.retry_at = time.monotonic() - 1
    stats.probe_running = True
    stats.record(False, 10)
    assert not stats.available()
    assert not stats.probe_running
    stats.samples.clear()
    stats.samples.append((time.monotonic()-301, False, 10000))
    assert stats.recent() == (0, 1.0, 0.0)


def test_cancelled_probe_releases_exclusive_slot():
    import time
    from types import SimpleNamespace
    async def run():
        entered = asyncio.Event()
        async def reply(**kwargs):
            entered.set()
            await asyncio.sleep(30)
        agent = TechnicalAgent(SimpleNamespace(messages=SimpleNamespace(create=reply)), 'test')
        agent.stats.set_penalty(.8)
        agent.stats.retry_at = time.monotonic()-1
        task = asyncio.create_task(agent.handle(make_request()))
        await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not agent.stats.probe_running
        assert not agent.stats.available()
    asyncio.run(run())
