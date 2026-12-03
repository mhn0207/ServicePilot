import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from core.intent_recognizer import IntentRecognizer
from core.conversation_state import merge_state
from agents.agent_orchestrator import BillingAgent, Request
from agents.tools import AgentToolSpec


@pytest.mark.parametrize(("message", "expected"), [
    ("请查ord-20261024的流水（ORD-20261024）", ["ORD-20261024"]),
    ("ORD-20261024、订单 #aB_12、order_id: cD-34 和 #4321", ["ORD-20261024", "aB_12", "cD-34", "4321"]),
    ("查XORD-20261024、ORD-202610241、ORD-20261024-01、ORD-20261024_A、ORD-１２３４５６７８", []),
    ("刚才查的是 ORD-20261024，现在改查 ORD-20261023 的流水", ["ORD-20261023"]),
    ("把订单号从 ORD-20261024 改为 ord-20261023", ["ORD-20261023"]),
    ("刚才查的是 ORD-20261024，现在查另外一单", []),
    ("现在改查另一单的流水，刚才查的是 ORD-20261024。", []),
    ("现在改查另一单的流水，刚才的订单是 ORD-20261024。", []),
    ("改查 ORD-20261023，刚才查的是 ORD-20261024。", ["ORD-20261023"]),
    ("改查另一单，刚才查的是 ORD-20261024，新订单号是 ORD-20261023。", ["ORD-20261023"]),
    ("从 ORD-20261024 改查 ORD-20261023 或 ORD-20261025", []),
    ("从 ORD-20261024 改查 ORD-20261023 或 ORD-20261025-01", []),
    ("从 ORD-20261024 改查 XORD-20261023", []),
    ("从 ORD-20261024 改查 ORD－20261023", []),
    ("请对比 ORD-20261024 和 ORD-20261023 的流水", ["ORD-20261024", "ORD-20261023"]),
    ("订单 ORD-20261024 已处理，现在改查登录 401", ["ORD-20261024"]),
])
def test_order_extraction_accepts_complete_identifiers_in_message_order(message, expected):
    recognizer = IntentRecognizer.__new__(IntentRecognizer)
    assert recognizer._extract_entities(message)["order_id"] == expected


def test_bare_order_switch_clears_previous_amount_date_and_sources_across_turns():
    recognizer = IntentRecognizer.__new__(IntentRecognizer)

    def turn(state, message, request_id):
        return merge_state(state, recognizer._extract_entities(message), "billing", message, request_id)

    initial = turn({}, "订单 ORD-20261024 昨天支付了199元", "first")
    assert initial["entities"]["amount"] == ["199元"]
    assert initial["entities"]["date"] == ["昨天"]
    switched = turn(initial, "改查 ORD-20261025 的流水", "second")
    followup = turn(switched, "这笔账单的流水是什么？", "third")
    assert followup["entities"]["order_id"] == ["ORD-20261025"]
    assert followup["entities"]["amount"] == []
    assert followup["entities"]["date"] == []
    assert followup["sources"] == {"order_id": "second"}


def test_same_sandbox_order_keeps_fields_from_legacy_lowercase_state():
    previous = {"domain": "commerce", "entities": {"order_id": ["ord-20261024"], "amount": ["199元"]},
                "sources": {"order_id": "first", "amount": "first"}}
    message = "查订单 ORD-20261024 的流水"
    entities = IntentRecognizer.__new__(IntentRecognizer)._extract_entities(message)
    current = merge_state(previous, entities, "billing", message, "second")
    assert current["entities"]["order_id"] == ["ORD-20261024"]
    assert current["entities"]["amount"] == ["199元"]
    assert current["sources"]["amount"] == "first"


@pytest.mark.parametrize('message,expected',[
 ('纠正：现在改为订单22222，之前的99元不属于这笔订单。', []),
 ('金额不是99元，是199元。', ['199元']),
 ('不是99元', []),
 ('99元不是这笔订单的金额', []),
 ('没有收到99元退款', ['99元']),
 ('订单22222支付99元，需要退款', ['99元']),
 ('99元不属于重复扣款，是正常续费', ['99元']),
])
def test_amount_extraction_respects_explicit_retraction(message, expected):
    result=IntentRecognizer.__new__(IntentRecognizer)._extract_entities(message)
    assert result['amount']==expected

@pytest.mark.parametrize('message', ['99元不属于这笔订单', '金额不是99元'])
def test_retraction_clears_same_order_amount_even_when_incoming_is_empty(message):
    previous={'domain':'commerce','entities':{'order_id':['22222'],'amount':['99元']},'sources':{'amount':'old'}}
    entities=IntentRecognizer.__new__(IntentRecognizer)._extract_entities(message)
    result=merge_state(previous,entities,'billing',message,'correction')
    assert result['entities']['order_id']==['22222']
    assert result['entities']['amount']==[]
    assert 'amount' not in result['sources']

@pytest.mark.parametrize('message,required', [
 ('取消自动续费是否自动退款？',True),
 ('取消自动扣费后，已经支付的钱会自动退回吗？',True),
 ('关闭自动扣款后还能退钱吗？',True),
 ('退订之后能退费吗？',True),
 ('请解释自动续订的规则',True),
 ('已经支付的钱会自动退回吗？',True),
 ('款项可以返还吗？',True),
 ('重复扣款需要什么资料？',True),
 ('退款多久到账',True),('请介绍退款政策',True),
 ('企业服务登录报错 401，而且订单 #44444 疑似重复扣款99元。请分别给出登录排障和账单核验建议。',True),
 ('请给出重复扣款的核验清单',True),
 ('列出企业订阅退费的处理步骤',True),
 ('登录返回401，帮我排查一下',True),
 ('金额不是99元，是199元；退款需要什么材料？',True),
 ('退款金额需要改为99元',False),
 ('自动扣费金额改为99元',False),
 ('退回的金额改为99元',False),
 ('快递退回仓库了吗？',False),
 ('你好',False),('订单号改为22222',False),
 ('更正一下，登录排障那条记录的订单号改为22222。',False),
 ('更正：重复扣款核验清单对应的订单号改为22222',False),
 ('更正登录排障记录订单号为22222；请列出后续排查步骤',True),
])
def test_policy_questions_require_actual_knowledge_tool_before_answer(message,required):
    calls=[]; returns=[]
    async def create(**kwargs):
        calls.append(kwargs)
        if kwargs.get('tool_choice'):
            return SimpleNamespace(content=[{'type':'tool_use','id':'search-one','name':'search_knowledge_base','input':{'query':message}}],stop_reason='tool_use')
        return SimpleNamespace(content=[{'type':'text','text':'已根据资料回答'}],stop_reason='end_turn')
    async def search(req,args):
        returns.append(args);return {'success':True,'documents':[{'title':'订阅','content':'取消不等于退款'}]}
    client=SimpleNamespace(messages=SimpleNamespace(create=create))
    agent=BillingAgent(client,'offline-test')
    agent.set_shared_tools({'search_knowledge_base':AgentToolSpec('search_knowledge_base','search',{'type':'object'},search)})
    result=asyncio.run(agent._call_llm(Request(message=message,user_id='test',conv_id='test')))
    assert bool(returns)==required
    if required:
        assert len(calls)==2
        assert any(b.get('type')=='tool_result' for m in calls[1]['messages'] if isinstance(m['content'],list) for b in m['content'])
