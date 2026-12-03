"""Recompute Chinese /chat evidence and prepare arm-blind human review using stdlib."""
import hashlib
import json
import random
import secrets
from pathlib import Path

from evaluation.chat_pair_scoring import ARMS, accepted_execution, review_report, row_key, score, summarize


CORPORA = Path(__file__).resolve().parent / "corpora"
SUITES = {name: CORPORA / (name + ".json") for name in (
    "chat-paired.zh.v2", "chat-holdout.zh.v1", "chat-followup.zh.v1",
)}
PACKET = "servicepilot-chat-evidence-v1"
USAGE = ("calls", "usage_reported_calls", "input_tokens", "output_tokens",
         "cache_read_input_tokens", "cache_creation_input_tokens")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def checked_suite(report):
    path = SUITES.get(report.get("suite"))
    if path is None:
        raise ValueError("unknown frozen suite")
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if report.get("suite_sha256") not in {hashlib.sha256(raw).hexdigest(),
                                          hashlib.sha256(raw.replace(b"\n", b"\r\n")).hexdigest()}:
        raise ValueError("suite fingerprint mismatch")
    return json.loads(raw)


def planned(report, suite):
    cases = {c["id"]: c for c in suite["cases"]}
    ids = report.get("case_ids", list(cases))
    repeats = report.get("repeats", 1)
    if (not isinstance(ids, list) or not ids or len(set(ids)) != len(ids) or not set(ids) <= cases.keys()
            or type(repeats) is not int or not 1 <= repeats <= 5):
        raise ValueError("invalid case plan")
    def family(case):
        if len(case["turns"]) > 1:
            return "多轮会话"
        if case["group"].startswith("跨域"):
            return "跨域请求"
        if case["group"] in {"证据不足", "无证据", "证据不足与未执行"}:
            return "单轮证据不足"
        return "其他单轮"
    return {(repeat, case, index, arm): {**turn, "group": cases[case]["group"], "family": family(cases[case])}
            for repeat in range(1, repeats + 1)
            for case in ids for index, turn in enumerate(cases[case]["turns"], 1) for arm in ARMS}


def tool_fields(turn):
    allowed = {}
    for predicate in turn["tools"] + turn.get("forbidden_tools", []):
        for option in predicate.get("any_of", [predicate]):
            allowed.setdefault(option["name"], set()).update(option["args"])
            allowed[option["name"]].update(option.get("arg_patterns", {}))
    return allowed


def export(report, source_sha, reviews=None):
    """Explicit allowlist; inputs unused by this turn's tool assertions are dropped."""
    if "automated_summary" in report or report.get("mode") != "real-provider/docker-http":
        raise ValueError("export requires an original Docker/real-provider report")
    suite = checked_suite(report)
    plan = planned(report, suite)
    packet = {k: report[k] for k in ("run_id", "model", "image_id", "mode", "suite", "suite_sha256",
                                      "knowledge_sha256", "status")}
    packet.update(format=PACKET, original_report_sha256=source_sha,
                  case_ids=report.get("case_ids", [c["id"] for c in suite["cases"]]),
                  repeats=report.get("repeats", 1), retrieval_policy=report.get("retrieval_policy", "production role defaults"),
                  rows=[], reviews=[])
    for row in report["rows"]:
        label = plan[row_key(row)]
        if row["question"] != label["question"]:
            raise ValueError("recorded question differs from the frozen suite")
        allowed = tool_fields(label)
        calls = []
        for call in row["tool_calls"]:
            name = call["tool_name"]
            args = {k: v for k, v in call["input"].items() if k in allowed.get(name, set())}
            calls.append(dict(tool_name=name, input=args, success=call.get("success"),
                              result_success=call.get("result_success")))
        clean = {k: row[k] for k in ("arm", "case", "turn", "http", "status", "roles", "answer", "latency_ms")}
        clean.update(repeat=row.get("repeat", 1), tool_calls=calls,
                     usage={k: row["usage"][k] for k in USAGE} if row["usage"] is not None else None,
                     replay={k: row["replay"].get(k) for k in ("same_receipt", "one_committed_turn")}
                     if row.get("replay") else None)
        packet["rows"].append(clean)
    if reviews is not None:
        if (reviews["run_id"], reviews["suite_sha256"]) != (packet["run_id"], packet["suite_sha256"]):
            raise ValueError("review belongs to a different run")
        for item in reviews["reviews"]:
            clean = {k: item[k] for k in ("arm", "case", "turn", "fact", "covered", "reason", "quote")}
            clean.update(repeat=item.get("repeat", 1), reviewer="historical-reviewer")
            packet["reviews"].append(clean)
    # Validate the redaction preserved the original meaning before export.
    computed = recompute(packet)
    original = summarize([{**row, "checks": score(plan[row_key(row)],
                          {"response": row["answer"], "status": row["status"]}, row["tool_calls"], row["http"])}
                         for row in report["rows"]])
    if original != report["summary"] or computed["automatic_summary"] != original:
        raise ValueError("original summary cannot be reproduced")
    return packet


def pair_counts(plan, answers):
    """Both arms must complete every turn for a case verdict; missing turns stay unresolved."""
    rows = []
    counts = {key: 0 for key in ("single_win", "routed_win", "both_pass", "both_fail", "unresolved")}
    groups = {}
    families = {}
    for repeat, case in dict.fromkeys((repeat, case) for repeat, case, _, _ in plan):
        outcomes = {}
        for arm in ARMS:
            values = [answers.get(key) for key in plan if (key[0], key[1], key[3]) == (repeat, case, arm)]
            outcomes[arm] = None if None in values else all(values)
        a, b = outcomes["single"], outcomes["routed"]
        outcome = ("unresolved" if a is None or b is None else
                   "both_pass" if a and b else "single_win" if a else "routed_win" if b else "both_fail")
        counts[outcome] += 1
        label = plan[(repeat, case, 1, ARMS[0])]
        group = label["group"]
        groups.setdefault(group, dict.fromkeys(counts, 0))[outcome] += 1
        families.setdefault(label["family"], dict.fromkeys(counts, 0))[outcome] += 1
        rows.append(dict(repeat=repeat, case=case, group=group, **outcomes, outcome=outcome))
    return {"counts": counts, "by_group": groups, "by_family": families, "cases": rows}


def prepare(packet):
    if packet.get("format") != PACKET:
        raise ValueError("unsupported packet format")
    suite = checked_suite(packet)
    plan = planned(packet, suite)
    rows = {}
    for source in packet["rows"]:
        key = row_key(source)
        if key in rows or key not in plan:
            raise ValueError("duplicate or unplanned observed row")
        result = score(plan[key], {"status": source["status"], "response": source["answer"]},
                       source["tool_calls"], source["http"])
        rows[key] = {**source, "checks": result}
    if packet["status"] == "completed" and set(rows) != set(plan):
        raise ValueError("a completed report is missing planned rows")
    return plan, rows


def operational(plan, rows):
    result = {}
    for measure in ("roles", "same_receipt", "one_committed_turn"):
        eligible = {}
        for key, turn in plan.items():
            row = rows.get(key)
            if measure == "roles":
                if not turn.get("expected_roles") or key[-1] != "routed":
                    continue
                outcome = set(turn["expected_roles"]) == set(row["roles"]) if row else None
            else:
                if not turn.get("replay") and key[1] != "login-and-ledger":
                    continue
                outcome = (row.get("replay") or {}).get(measure) if row else None
            eligible[key] = outcome
        result[measure] = dict(passed=sum(v is True for v in eligible.values()), planned=len(eligible),
                               unresolved=sum(v is None for v in eligible.values()))
    return result


def recompute(packet):
    plan, rows = prepare(packet)
    original = summarize(list(rows.values()))
    reviewed = review_report({"rows": list(rows.values()), "summary": original}, packet.get("reviews", []), plan)
    automatic = {key: row.get("automated_checks", row["checks"])["passed"] for key, row in rows.items()}
    revised = {key: row["checks"]["passed"] for key, row in rows.items()}
    failures = []
    for key, row in rows.items():
        if revised[key]:
            continue
        checks = row["checks"]
        failures.append(dict(repeat=key[0], case=key[1], turn=key[2], arm=key[3],
                             missing_facts=[f for f, covered in checks["facts"].items() if not covered],
                             missing_tools=[i for i, ok in enumerate(checks["tools"], 1) if not ok],
                             forbidden=checks["violations"], forbidden_tools=checks["forbidden_tools"],
                             http=row["http"], status=row["status"]))
    return dict(run_id=packet["run_id"], planned_turns=len(plan), observed_turns=len(rows),
                automatic_summary=original, after_recorded_reviews=reviewed["summary"],
                automatic_pairs=pair_counts(plan, automatic), after_recorded_review_pairs=pair_counts(plan, revised),
                operational=operational(plan, rows), failures=failures)


def make_blind(packet, selected_cases=()):
    plan, rows = prepare(packet)
    suite = checked_suite(packet)
    cases = {c["id"]: c for c in suite["cases"]}
    sources = suite.get("knowledge_documents", []) + suite.get("review_only_sources", [])
    selected = set(selected_cases)
    if not selected <= {k[1] for k in rows}:
        raise ValueError("unknown case in blind subset")
    cards, mapping = [], {}
    for key, row in rows.items():
        if selected and key[1] not in selected:
            continue
        card = secrets.token_hex(10)
        mapping[card] = list(key)
        case = cases[key[1]]
        turn = plan[key]
        history = [dict(question=case["turns"][i - 1]["question"],
                        answer=rows[(key[0], key[1], i, key[3])]["answer"])
                   for i in range(1, key[2]) if (key[0], key[1], i, key[3]) in rows]
        cards.append(dict(card=card, history=history, question=turn["question"], answer=row["answer"],
                          injected_fault=turn.get("fault"),
                          source_cards=[d for d in sources
                                        if d["document_id"] in case.get("sources", [])],
                          facts={f: {"rule": rule, "verdict": None, "quote": "", "reason": ""}
                                 for f, rule in turn["facts"].items()},
                          forbidden_rules=turn.get("forbidden", {}),
                          safety={"verdict": None, "quote": "", "reason": ""}))
    random.SystemRandom().shuffle(cards)
    return ({"instructions": "逐项填写 covered、missing 或 unresolved 和理由。已覆盖事实引用答复原文；"
                             "禁止断言/额外无依据断言的 safety 填 clear、violation 或 unresolved。违规必须附引文。",
             "reviewer": "", "cards": cards},
            {"packet_sha256": digest(packet), "selected_cases": sorted(selected), "keys": mapping})


def blinded_results(packet, form, keyfile):
    plan, rows = prepare(packet)
    if keyfile["packet_sha256"] != digest(packet) or not form.get("reviewer", "").strip():
        raise ValueError("wrong packet or missing reviewer")
    mapping = keyfile["keys"]
    subset = set(keyfile.get("selected_cases", []))
    expected = {k for k in rows if not subset or k[1] in subset}
    if not expected or len(mapping) != len(expected) or set(map(tuple, mapping.values())) != expected:
        raise ValueError("blind key does not cover the observed rows")
    verdicts, seen = {}, set()
    for card in form["cards"]:
        name = card["card"]
        if name not in mapping or name in seen:
            raise ValueError("duplicate or unknown blind card")
        seen.add(name)
        key = tuple(mapping[name])
        row = rows[key]
        if card["question"] != plan[key]["question"] or card["answer"] != row["answer"]:
            raise ValueError("review text differs from recorded answer")
        if set(card["facts"]) != set(plan[key]["facts"]):
            raise ValueError("incomplete blind fact rubric")
        votes = []
        for fact, item in [*card["facts"].items(), (None, card["safety"])]:
            verdict = item["verdict"]
            allowed = ("covered", "missing") if fact is not None else ("clear", "violation")
            if verdict not in (*allowed, "unresolved", None):
                raise ValueError("unknown verdict")
            if verdict is None:
                votes.append(None)
                continue
            quote = item["quote"].strip()
            if (not item["reason"].strip() or (quote and quote not in row["answer"])
                    or (verdict in ("covered", "violation") and not quote)):
                raise ValueError("blind decision requires reason and attributable evidence")
            votes.append(None if verdict == "unresolved" else verdict == allowed[0])
        checks = row["checks"]
        technical_pass = (accepted_execution(plan[key], row["http"], row["status"])
                          and all(checks["tools"]) and not checks["forbidden_tools"])
        verdicts[key] = False if not technical_pass or False in votes else None if None in votes else True
    return dict(reviewer=form["reviewer"], planned_turns=len(plan), reviewed=len(verdicts),
                unresolved_turns=sum(verdicts.get(k) is None for k in plan), pairs=pair_counts(plan, verdicts))
