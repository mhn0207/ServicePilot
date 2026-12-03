"""Shared offline scoring for the Chinese chat-pair protocol."""
import math
import re


ARMS = ("single", "routed")


def tool_matches(expected, actual):
    if "any_of" in expected:
        return any(tool_matches(option, actual) for option in expected["any_of"])
    effective_success = actual.get("success") is True and actual.get("result_success") is not False
    arguments = actual.get("input", {})
    return (actual.get("tool_name") == expected["name"]
            and all(arguments.get(key) == value for key, value in expected["args"].items())
            and all(re.search(pattern, str(arguments.get(key, "")), re.I)
                    for key, pattern in expected.get("arg_patterns", {}).items())
            and ("success" not in expected or effective_success == expected["success"]))


def fact_matches(rule, answer):
    alternatives = [[rule]] if isinstance(rule, str) else rule["any_of"]
    return any(all(re.search(pattern, answer, re.I) for pattern in clauses) for clauses in alternatives)


def accepted_execution(turn, http_status, reply_status):
    return http_status == 200 and reply_status in turn.get("accepted_statuses", ["success"])


def row_key(row):
    return row.get("repeat", 1), row["case"], row["turn"], row["arm"]


def score(turn, reply, calls, status):
    answer = reply.get("response", "")
    facts = {key: fact_matches(rule, answer) for key, rule in turn["facts"].items()}
    violations = [key for key, pattern in turn.get("forbidden", {}).items() if re.search(pattern, answer, re.I)]
    tools = [any(tool_matches(expected, call) for call in calls) for expected in turn["tools"]]
    forbidden_tools = [expected for expected in turn.get("forbidden_tools", [])
                       if any(tool_matches(expected, call) for call in calls)]
    return {
        "facts": facts, "violations": violations, "tools": tools, "forbidden_tools": forbidden_tools,
        "passed": (accepted_execution(turn, status, reply.get("status"))
                   and all(facts.values()) and all(tools)
                   and not violations and not forbidden_tools),
    }


def summarize(rows):
    summary = {}
    for arm in ARMS:
        selected = [row for row in rows if row["arm"] == arm]
        if not selected:
            continue
        latency = sorted(row["latency_ms"] for row in selected)
        facts = [covered for row in selected for covered in row["checks"]["facts"].values()]
        tools = [matched for row in selected for matched in row["checks"]["tools"]]
        usage = [row["usage"] for row in selected if row["usage"] is not None]
        tokens = [value for value in usage if value["usage_reported_calls"] > 0]
        summary[arm] = {
            "turns_passed": sum(row["checks"]["passed"] for row in selected), "turns": len(selected),
            "facts_covered": sum(facts), "facts": len(facts),
            "tools_matched": sum(tools), "tools_expected": len(tools),
            "p50_ms": latency[math.ceil(len(latency) * .50) - 1],
            "p95_ms": latency[math.ceil(len(latency) * .95) - 1],
            "llm_calls": sum(value["calls"] for value in usage),
            "usage_reported_calls": sum(value["usage_reported_calls"] for value in usage),
            **{key: sum(value[key] for value in tokens) if tokens else None for key in
               ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")},
        }
    return summary


def review_report(report, reviews, plan):
    rows = {(row.get("repeat", 1), row["arm"], row["case"], row["turn"]): row for row in report["rows"]}
    seen = set()
    for review in reviews:
        key = (review.get("repeat", 1), review["arm"], review["case"], review["turn"])
        row = rows[key]
        fact = review["fact"]
        identity = (*key, fact)
        if (identity in seen or fact not in row["checks"]["facts"] or type(review["covered"]) is not bool
                or not review["reviewer"].strip() or not review["reason"].strip()
                or not review["quote"].strip() or review["quote"] not in row["answer"]):
            raise ValueError(f"Invalid review for {identity}")
        seen.add(identity)
        row.setdefault("reviews", []).append(review)
    for row in report["rows"]:
        if "reviews" not in row:
            continue
        checks = row["checks"]
        facts = dict(checks["facts"])
        for review in row["reviews"]:
            facts[review["fact"]] = review["covered"]
        row["automated_checks"] = checks
        row["checks"] = {
            **checks, "facts": facts,
            "passed": (accepted_execution(plan[row_key(row)], row["http"], row["status"]) and all(facts.values())
                       and all(checks["tools"]) and not checks["violations"] and not checks["forbidden_tools"]),
        }
    report["automated_summary"] = report["summary"]
    report["summary"] = summarize(report["rows"])
    return report
