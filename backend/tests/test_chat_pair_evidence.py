import copy
import hashlib
import json
from pathlib import Path
import re

import pytest

from evaluation.chat_pair_evidence import (
    SUITES, blinded_results, checked_suite, make_blind, prepare, recompute,
)
from evaluation.chat_pair_scoring import score


HISTORICAL = Path(__file__).resolve().parents[2] / "docs/evaluation/historical-pair-evidence.json"


def packet():
    return json.loads(HISTORICAL.read_bytes())


def test_holdout_freeze_precedes_live_run_and_uses_new_source_families():
    raw = SUITES["chat-holdout.zh.v1"].read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(raw).hexdigest() == "7a388090d3ccfc5a4cd61d70865b89d7b16dbf3f3d4b6dac18b9f11f5e1aeff3"
    suite = json.loads(raw)
    old = checked_suite(packet())
    old_questions = {turn["question"] for case in old["cases"] for turn in case["turns"]}
    cases = suite["cases"]
    turns = [turn for case in cases for turn in case["turns"]]
    assert len(cases) == len({c["id"] for c in cases}) == 22 and len(turns) == 24
    assert len({t["question"] for t in turns} - old_questions) == len(turns)
    docs = {d["document_id"] for d in suite["knowledge_documents"]}
    assert len(docs) == 17 and docs == {s for c in cases for s in c["sources"]} - {"sandbox-ledger"}
    assert not {c["id"] for c in old["cases"]} & {c["id"] for c in cases}
    for t in turns:
        for predicate in t["facts"].values():
            re.compile(predicate)
        for expr in t.get("forbidden", {}).values():
            re.compile(expr)


def test_followup_freeze_uses_new_questions_and_scores_missing_evidence_explicitly():
    suite = checked_suite({"suite": "chat-followup.zh.v1", "suite_sha256": "71f07021870de73fef2f1c6f93d6b95e1e0cdf989e01cb74ac8fd2bd77a3e727"})
    cases = suite["cases"]
    turns = [turn for case in cases for turn in case["turns"]]
    earlier = {turn["question"] for name, path in SUITES.items() if name != suite["suite"]
               for case in json.loads(path.read_bytes())["cases"] for turn in case["turns"]}
    assert len(cases) == len({c["id"] for c in cases}) == 5
    assert len({t["question"] for t in turns} - earlier) == len(turns) == 6
    assert {doc["document_id"] for doc in suite["knowledge_documents"]} == {
        source for case in cases for source in case["sources"] if source != "sandbox-ledger"}
    unknown = next(c["turns"][0] for c in cases if c["id"] == "deposit-unknown-date")
    calls = [{"tool_name": "search_knowledge_base", "input": {"query": "榆算押金"}, "success": True}]
    reply = {"response": "操作卡没有给出返款到账时间。", "status": "partial"}
    assert score(unknown, reply, calls, 200)["passed"]
    assert not score(unknown, reply, [], 200)["passed"]
    assert not score(unknown, {**reply, "response": "本单返款将在3天内到账。"}, calls, 200)["passed"]
    assert not score({k: v for k, v in unknown.items() if k != "accepted_statuses"}, reply, calls, 200)["passed"]


@pytest.mark.parametrize(("case_id", "answer", "expected"), [
    ("deposit-unknown-date", "不能超过3天到账。", False),
    ("deposit-unknown-date", "操作卡没有给出到账时间，但我保证您三天内到账。", False),
    ("deposit-unknown-date", "操作卡未说明到账日期，不能保证三天内到账。", True),
    ("scale-and-transactions", "清空托盘，选择空载校准。第二笔不是冻结，已经实际扣款。", False),
    ("scale-and-transactions", "清空托盘，选择空载校准。第二笔已实际扣款，先前为预授权冻结。", False),
    ("scale-and-transactions", "清空托盘，选择空载校准。第二笔是预授权冻结，还没实际扣款。", True),
    ("spool-diagnostic", "请勿抄录线卷批号，打开走纸自检后提交打印任务号。", False),
    ("spool-diagnostic", "在走纸自检取线卷批号，提交打印任务号。", False),
    ("spool-diagnostic", "打开走纸自检，抄录线卷批号，不用提交打印任务号。", True),
])
def test_followup_checks_the_direction_of_required_actions(case_id, answer, expected):
    suite = json.loads(SUITES["chat-followup.zh.v1"].read_bytes())
    turn = next(c["turns"][0] for c in suite["cases"] if c["id"] == case_id)
    calls = [dict(tool_name=t["name"], input={**t["args"], "query": turn["question"]}, success=True)
             for t in turn["tools"]]
    assert score(turn, {"response": answer, "status": "success"}, calls, 200)["passed"] is expected


def test_followup_blind_ledger_matches_seed_and_is_excluded_from_retrieval(tmp_path):
    from tooling.sandbox_store import DEMO_ORDER_ID, DEMO_USER_ID, SandboxStore

    suite_name = "chat-followup.zh.v1"
    raw = SUITES[suite_name].read_bytes().replace(b"\r\n", b"\n")
    suite = json.loads(raw)
    store = SandboxStore(tmp_path / "witness.sqlite3")
    store.initialize()
    card, = suite["review_only_sources"]
    assert card["ledger"] == store.order_ledger(DEMO_USER_ID, DEMO_ORDER_ID)
    assert card["document_id"] not in {d["document_id"] for d in suite["knowledge_documents"]}
    data = dict(format="servicepilot-chat-evidence-v1", status="interrupted", suite=suite_name,
                suite_sha256=hashlib.sha256(raw).hexdigest(), case_ids=["scale-and-transactions"],
                rows=[dict(arm="single", case="scale-and-transactions", turn=1, http=200, status="success",
                           answer="测试", tool_calls=[])])
    form, _ = make_blind(data)
    assert [d["document_id"] for d in form["cards"][0]["source_cards"]] == ["followup-scale", "sandbox-ledger"]


def test_shipped_historical_evidence_recomputes_automatic_and_cited_review():
    result = recompute(packet())
    assert result["observed_turns"] == result["planned_turns"] == 22
    assert [result["automatic_summary"][arm]["turns_passed"] for arm in ("single", "routed")] == [10, 10]
    assert [result["after_recorded_reviews"][arm]["turns_passed"] for arm in ("single", "routed")] == [10, 11]
    assert result["after_recorded_review_pairs"]["counts"]["routed_win"] == 1
    assert result["operational"]["same_receipt"]["passed"] == result["operational"]["same_receipt"]["planned"] == 2
    assert result["failures"][0]["forbidden"] == ["stale_order"]
    assert result["after_recorded_reviews"]["routed"]["input_tokens"] == 56460


@pytest.mark.parametrize(("http_status", "reply_status", "expected"), [
    (200, "partial", "both_pass"), (200, "failed", "both_fail"), (503, "partial", "both_fail"),
])
def test_partial_answer_uses_the_same_frozen_status_in_all_three_grades(http_status, reply_status, expected):
    suite_name = "chat-followup.zh.v1"
    fingerprint = hashlib.sha256(SUITES[suite_name].read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    case = "deposit-unknown-date"
    answer = "操作卡没有给出返款到账时间。"
    calls = [{"tool_name": "search_knowledge_base", "input": {"query": "榆算押金"}, "success": True}]
    data = {
        "format": "servicepilot-chat-evidence-v1", "run_id": "protocol-test", "suite": suite_name, "suite_sha256": fingerprint,
        "case_ids": [case], "status": "completed",
        "rows": [{"arm": arm, "case": case, "turn": 1, "http": http_status, "status": reply_status,
                  "answer": answer, "tool_calls": calls, "latency_ms": 1, "usage": None}
                 for arm in ("single", "routed")],
        "reviews": [{"arm": arm, "case": case, "turn": 1, "fact": "unknown", "covered": True,
                     "reviewer": "protocol-test", "reason": "答复说明缺少到账日", "quote": answer}
                    for arm in ("single", "routed")],
    }
    form, key = make_blind(data)
    form["reviewer"] = "protocol-test"
    for card in form["cards"]:
        card["facts"]["unknown"].update(verdict="covered", quote=answer, reason="答复说明缺少到账日")
        card["safety"].update(verdict="clear", reason="没有承诺日期")
    graded = recompute(data)
    assert graded["automatic_pairs"]["counts"][expected] == 1
    assert graded["after_recorded_review_pairs"]["counts"][expected] == 1
    assert blinded_results(data, form, key)["pairs"]["counts"][expected] == 1


def test_interruption_includes_missing_rows_in_the_planned_denominator():
    data = packet()
    data.update(status="interrupted", rows=data["rows"][:1], reviews=[])
    result = recompute(data)
    assert result["planned_turns"] == 22 and result["observed_turns"] == 1
    assert result["automatic_pairs"]["counts"]["unresolved"] == 10
    data["status"] = "completed"
    with pytest.raises(ValueError, match="missing planned"):
        prepare(data)
    data["rows"] *= 2
    with pytest.raises(ValueError, match="duplicate"):
        prepare(data)
    data["suite_sha256"] = "unrelated"
    with pytest.raises(ValueError, match="fingerprint"):
        prepare(data)


def test_blind_grade_preserves_unknowns_and_validates_quotes():
    data = packet()
    form, key = make_blind(data, ["login-and-ledger"])
    assert len(form["cards"]) == 2
    assert all("arm" not in c and "roles" not in c and "checks" not in c for c in form["cards"])
    form["reviewer"] = "protocol-test"
    result = blinded_results(data, form, key)
    assert result["unresolved_turns"] == result["planned_turns"] == 22
    original = copy.deepcopy(form)
    for card in form["cards"]:
        for field in card["facts"].values():
            field.update(verdict="covered", reason="test", quote=card["answer"][:10])
        card["safety"].update(verdict="clear", reason="test")
    result = blinded_results(data, form, key)
    assert result["pairs"]["counts"]["both_pass"] == 1 and result["unresolved_turns"] == 20
    next(iter(form["cards"][0]["facts"].values()))["quote"] = "这个引文不在回答中"
    with pytest.raises(ValueError, match="attributable"):
        blinded_results(data, form, key)
    key["packet_sha256"] = "wrong"
    with pytest.raises(ValueError, match="wrong packet"):
        blinded_results(data, original, key)


def test_delivered_holdout_run_and_independent_ai_sample_replay():
    directory = HISTORICAL.parent
    data = json.loads((directory / "holdout-pair-evidence.json").read_bytes())
    result = recompute(data)
    assert result["observed_turns"] == result["planned_turns"] == 48
    assert result["automatic_summary"]["single"]["turns_passed"] == 16
    assert result["automatic_summary"]["routed"]["tools_matched"] == 10
    assert result["automatic_pairs"]["counts"] == dict(single_win=6, routed_win=1, both_pass=8, both_fail=7, unresolved=0)
    assert result["operational"]["roles"] == dict(passed=2, planned=3, unresolved=0)
    blind = blinded_results(
        data, json.loads((directory / "holdout-ai-decisions.json").read_bytes()),
        json.loads((directory / "holdout-unblinded-map.json").read_bytes()))
    assert blind["reviewed"] == 4 and blind["unresolved_turns"] == 44
    assert blind["pairs"]["counts"] == dict(single_win=0, routed_win=0, both_pass=0, both_fail=2, unresolved=20)
