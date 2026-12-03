"""Two instances, one SQLite volume and Redis, no external model.

From the repository root (PowerShell):
  backend/.venv/Scripts/python.exe -X utf8 backend/data/eval/interview-52dc834/retry/run_retry.py --image servicepilot-local-verify:a31b36f --output backend/data/eval/retry-new.json

A current production image also works. Compare its application sources before sending requests.
The deterministic confirmation command bypasses model generation. This tests one local
Docker host, a single burst and replay AFTER successful commit and graceful shutdown.
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "backend/scripts/benchmark_chat_http.py").is_file())
sys.path.insert(0, str(ROOT / "docs/benchmarks/local-20261203/chat"))
from run import app_fingerprint, model_totals, bench

docker = bench.docker
ORDER = "ORD-20261024"
MESSAGE = "确认提交退款核验 " + ORDER
N = 32


def body(conv):
    return {"conv_id": conv, "client_request_id": "confirm-" + conv,
            "user_id": "u1001", "message": MESSAGE}


def db_rows(api):
    return json.loads(docker("exec", api, "python", "-c",
        "import sqlite3,json; db=sqlite3.connect('file:/app/data/sandbox/business.sqlite3?mode=ro',uri=True); "
        "print(json.dumps(db.execute('select order_id,review_id,status from refund_reviews').fetchall()))"))


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


async def history_ok(client, conv, reply):
    response = await client.get("/conversation/history", params={"conv_id": conv, "include_request_ids": "true"})
    if response.status_code != 200 or not reply.get("response"):
        return False
    return [(m["role"], m["content"], m.get("client_request_id")) for m in response.json()["messages"]] == [
        ("user", MESSAGE, body(conv)["client_request_id"]),
        ("assistant", reply["response"], body(conv)["client_request_id"])]


async def exercise(apis, token, report):
    # Send both types of request to each instance. Start from an empty review table.
    jobs = [(i % 2, conv) for i in range(N) for conv in ("same", f"independent-{i}")]
    report["planned"] = len(jobs)
    report["before"] = [db_rows(api) for api in apis]
    if report["before"] != [[], []]:
        raise RuntimeError("Fresh databases required")
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=65, trust_env=False,
                                 base_url=bench.endpoint(apis[0])) as a, httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, timeout=65, trust_env=False,
            base_url=bench.endpoint(apis[1])) as b:
        clients = [a, b]
        baseline = [await model_totals(c) for c in clients]
        start = asyncio.Event()

        async def send(worker, conv):
            await start.wait()
            row = await bench.chat(clients[worker], body(conv), conv, worker)
            reply = row["result"]
            return {
                "instance": "AB"[worker], "conversation": conv, "http": row["http"], "ok": row["ok"],
                "error": row["error"], "ms": row["ms"], "receipt_sha256": digest(reply),
                "request_id": reply.get("request_id"),
                "review_ids": re.findall(r"RFD-[0-9A-F]{32}", reply.get("response", "")),
                "conversation_matches": reply.get("conv_id") == conv,
            }, reply

        pending = [asyncio.create_task(send(*job)) for job in jobs]
        await asyncio.sleep(0)
        t0 = time.perf_counter()
        start.set()
        responses = await asyncio.gather(*pending)
        report["burst_seconds"] = round(time.perf_counter() - t0, 4)
        rows = report["rows"] = [row for row, _ in responses]
        replies = {row["conversation"]: reply for row, reply in responses}
        report["after_burst"] = [db_rows(api) for api in apis]
        report["http"] = dict(Counter(str(r["http"]) for r in rows))
        report["ok"] = sum(r["ok"] for r in rows)
        report["same_receipts"] = len({r["receipt_sha256"] for r in rows if r["conversation"] == "same"})
        report["distinct_request_ids"] = len({r["request_id"] for r in rows if r["request_id"]})
        report["histories_ok_by_instance"] = {}
        for name, c in zip("AB", clients):
            report["histories_ok_by_instance"][name] = sum(await asyncio.gather(
                *(history_ok(c, conv, reply) for conv, reply in replies.items())))
        calls_a = await model_totals(a) - baseline[0]

        # independent-0 was submitted to A only. Its replica B must preserve the response.
        docker("stop", "-t", "10", apis[0])
        report["a_stopped"] = docker("inspect", "--format", "{{.State.Running}}", apis[0]) == "false"
        probe = "independent-0"
        replay = await b.post("/chat", json=body(probe))
        conflict = await b.post("/chat", json={**body(probe), "message": "不同的消息"})
        report["replay_http"] = replay.status_code
        report["replay_identical"] = replay.status_code == 200 and replay.json() == replies[probe]
        report["conflict_http"] = conflict.status_code
        report["history_after_replay_ok"] = await history_ok(b, probe, replies[probe])
        report["final_db"] = db_rows(apis[1])
        report["model_calls_delta"] = [calls_a, await model_totals(b) - baseline[1]]
        db = report["final_db"]
        report["checks"] = {
            "all_success": report["ok"] == len(jobs) and all(r["conversation_matches"] for r in rows),
            "same_receipt": report["same_receipts"] == 1,
            "distinct_turns": report["distinct_request_ids"] == N + 1,
            "history_both": report["histories_ok_by_instance"] == {"A": N + 1, "B": N + 1},
            "one_matching_pending_review": len(db) == 1 and db[0][0] == ORDER and db[0][2] == "pending_manual_review"
                and report["after_burst"] == [db, db] and all(r["review_ids"] == [db[0][1]] for r in rows),
            "replay_after_stop": report["a_stopped"] and report["replay_identical"],
            "conflict": conflict.status_code == 409 and report["history_after_replay_ok"],
            "no_model_calls": report["model_calls_delta"] == [0, 0],
        }


def run(image, report):
    prefix = "sp-dual-" + secrets.token_hex(5)
    report["stack"] = prefix
    redis, chroma, volume = [prefix + "-" + s for s in ("redis", "chroma", "sqlite")]
    apis = [prefix + "-" + name for name in ("a", "b")]
    token = secrets.token_urlsafe(32)
    settings = {
        "SERVICEPILOT_ENV": "development", "SERVICEPILOT_SANDBOX_ENABLED": "true",
        "SERVICEPILOT_API_TOKENS": json.dumps({token: {"user_id": "u1001", "role": "admin"}}),
        "SERVICEPILOT_SEED_DEMO_DOCS": "false", "MCP_EXTERNAL_ENABLED": "false",
        "ANONYMIZED_TELEMETRY": "FALSE", "ANTHROPIC_API_KEY": "unused-local-placeholder",
        "ANTHROPIC_MODEL": "offline", "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
        "REDIS_URL": f"redis://{redis}:6379/0", "CHROMA_HOST": chroma, "CHROMA_PORT": "8000",
    }
    port = ["-p", "127.0.0.1::8000"]
    with ExitStack() as stack:
        docker("network", "create", prefix)
        stack.callback(docker, "network", "rm", prefix)
        docker("volume", "create", volume)
        stack.callback(docker, "volume", "rm", volume)
        bench.run_container(stack, prefix, redis, "redis:7-alpine")
        bench.run_container(stack, prefix, chroma, "chromadb/chroma:0.5.23", *port, "-e", "ANONYMIZED_TELEMETRY=FALSE")
        bench.wait_http(bench.endpoint(chroma) + "/api/v1/heartbeat", chroma)
        for api in apis:
            bench.run_container(stack, prefix, api, image, *port, "-v", volume + ":/app/data/sandbox",
                                *(arg for key in settings for arg in ("-e", key)), env={**os.environ, **settings})
            bench.wait_http(bench.endpoint(api) + "/health", api)
            report.setdefault("app_sources", []).append(app_fingerprint(api))
        asyncio.run(exercise(apis, token, report))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "Single Docker host, two direct HTTP API endpoints, shared Redis, Chroma and SQLite volume. "
                 "One mixed cold-order burst. Deterministic confirmation path. Graceful stop after commit.",
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "images": {tag: docker("image", "inspect", "--format", "{{.Id}}", tag)
                   for tag in (args.image, "redis:7-alpine", "chromadb/chroma:0.5.23")},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        try:
            run(args.image, report)
            report["status"] = "passed" if all(report["checks"].values()) else "failed"
        except BaseException as ex:
            report.update(status="interrupted", error_type=type(ex).__name__)
            raise
        finally:
            report["finished_utc"] = datetime.now(timezone.utc).isoformat()
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))
    if report["status"] != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
