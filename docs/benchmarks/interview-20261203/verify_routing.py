"""Check the reported primary+supporting role set on new synthetic tickets.

Run from the repository root using the backend virtual environment.
Only send curated synthetic messages to the configured provider.
"""
import argparse
import asyncio
import hashlib
import json
import secrets
import subprocess
import sys
from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "docs/benchmarks/local-20261203/chat"))
from run import app_fingerprint, bench

# Freeze exact expected sets before sending any request.
CASES = [
    ("technical", "登录企业控制台时页面显示 HTTP 401，建议按什么顺序检查？", ["technical"]),
    ("technical", "客户系统的报表导出接口持续报 HTTP 500，我应该先记录哪些排障信息？", ["technical"]),
    ("technical", "公司管理员能进这个资源，我用子账号访问得到 403，需要检查什么？", ["technical"]),
    ("billing", "财务发现月度订阅账单多扣了 500 元，请问需要提供什么才能核对？", ["billing"]),
    ("billing", "公司发票的税号填写有误，我想咨询重新开票需要准备哪些材料。", ["billing"]),
    ("cross-domain", "报表接口返回 500 请给排查步骤。也请核对沙盒订单 ORD-20261024 的扣款状态。", ["technical", "billing"]),
    ("cross-domain", "新同事打不开企业资源，返回 403，请帮我排查；同时核对沙盒订单 ORD-20261024 的两条流水。", ["technical", "billing"]),
    ("billing-only", "刚才登录曾经报 401，但已经恢复了，不用排查；只帮我核对沙盒订单 ORD-20261024 的两笔流水。", ["billing"]),
    ("billing-only", "接口 500 的事同事已处理，这轮只想问发票抬头写错怎么处理。", ["billing"]),
    ("general", "你好，你能帮我做什么？", ["general"]),
    ("handoff", "请直接帮我转人工客服，我想跟工作人员沟通。", ["escalation"]),
    ("handoff", "这笔扣款争议请转人工客服，我希望由工作人员跟进。", ["escalation"]),
]


async def exercise(url, token, prefix):
    rows = []
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=url + "/api/servicepilot", headers=headers,
                                 timeout=65, trust_env=False) as client:
        for i, (category, prompt, expected) in enumerate(CASES, 1):
            payload = bench.payload({"question": prompt}, f"{prefix}-{i}")
            observed = await bench.chat(client, payload, category, i)
            reply = observed["result"]
            roles = reply.get("agent_types", [])
            usage = observed.get("usage") or {}
            rows.append({
                "case": i, "category": category, "prompt": prompt, "expected_roles": expected,
                "actual_roles": roles, "primary": reply.get("primary_agent"),
                "http": observed["http"], "business_ok": observed["ok"],
                "routing_matches": observed["http"] == 200 and set(expected) == set(roles),
                "calls_with_usage": usage.get("usage_reported_calls", 0),
            })
            print(f"{i:02d} {category} expected={expected} actual={roles} http={observed['http']}", flush=True)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--provider-env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output path")
    settings = bench.provider_from(args.provider_env)
    prefix = "sp-route-" + secrets.token_hex(5)
    token, other = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    report = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "model": settings["ANTHROPIC_MODEL"],
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "config": "Single FastAPI via local Docker Nginx; intent fast path off; external MCP off",
        "success_definition": "HTTP 200 and exact role-set match. Answer quality is outside this check.",
    }
    with ExitStack() as stack:
        url, api, _ = bench.start_stack(stack, prefix, args.image, settings, token, other)
        report["source"] = app_fingerprint(api)
        report["rows"] = asyncio.run(exercise(url, token, prefix))
    by_category = defaultdict(lambda: {"matched": 0, "tested": 0})
    for row in report["rows"]:
        group = by_category[row["category"]]
        group["matched"] += row["routing_matches"]
        group["tested"] += 1
    report["categories"] = dict(by_category)
    report["route_matches"] = sum(r["routing_matches"] for r in report["rows"])
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    bench.write_json(args.output, report)


if __name__ == "__main__":
    main()
