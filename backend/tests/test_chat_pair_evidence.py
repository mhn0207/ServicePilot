import copy
import hashlib
import json
from pathlib import Path
import re

import pytest

from evaluation.chat_pair_evidence import (
    SUITES, blinded_results, checked_suite, make_blind, prepare, recompute,
)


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


def test_shipped_historical_evidence_recomputes_automatic_and_cited_review():
    result = recompute(packet())
    assert result["observed_turns"] == result["planned_turns"] == 22
    assert [result["automatic_summary"][arm]["turns_passed"] for arm in ("single", "routed")] == [10, 10]
    assert [result["after_recorded_reviews"][arm]["turns_passed"] for arm in ("single", "routed")] == [10, 11]
    assert result["after_recorded_review_pairs"]["counts"]["routed_win"] == 1
    assert result["operational"]["same_receipt"]["passed"] == result["operational"]["same_receipt"]["planned"] == 2
    assert result["failures"][0]["forbidden"] == ["stale_order"]
    assert result["after_recorded_reviews"]["routed"]["input_tokens"] == 56460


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
