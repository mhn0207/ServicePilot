"""Run a bounded live benchmark against the default API and checked-in Nginx gateway."""
import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import random
import secrets
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from evaluate_chat_pairs import docker, run_container, wait_http, endpoint, score, SUITE

CASES = ("login", "ledger", "login-and-ledger", "access-and-ledger")
LEVELS = (1, 4, 8)
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def write_json(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def provider_from(path):
    settings = dotenv_values(path, interpolate=False)
    provider = {key: settings[key] for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL")
                if settings.get(key)}
    if not {"ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"}.issubset(provider):
        raise ValueError("Missing model settings")
    return provider


def start_stack(stack, prefix, image, provider, token, other_token):
    network = docker("network", "create", prefix)
    stack.callback(docker, "network", "rm", network, check=False)
    redis, chroma, api, frontend, gateway = (f"{prefix}-{name}" for name in
                                             ("redis", "chroma", "api", "web", "nginx"))
    run_container(stack, network, redis, "redis:7-alpine", command=("redis-server", "--appendonly", "yes"))
    run_container(stack, network, chroma, "chromadb/chroma:0.5.23",
                  "-p", "127.0.0.1::8000", "-e", "ANONYMIZED_TELEMETRY=FALSE",
                  "-e", "IS_PERSISTENT=TRUE", "-e", "PERSIST_DIRECTORY=/chroma/chroma")
    wait_http(f"{endpoint(chroma)}/api/v1/heartbeat", chroma)
    settings = {
        "SERVICEPILOT_ENV": "development",
        "SERVICEPILOT_API_TOKENS": json.dumps({
            token: {"user_id": "u1001", "role": "admin"},
            other_token: {"user_id": "benchmark-other", "role": "user"},
        }),
        "SERVICEPILOT_SANDBOX_ENABLED": "true",
        "SERVICEPILOT_SEED_DEMO_DOCS": "true",
        "INTENT_EMBEDDING_ENABLED": "true",
        "INTENT_EMBEDDING_PROVIDER": "local",
        "SERVICEPILOT_INTENT_FAST_PATH": "false",
        "MCP_EXTERNAL_ENABLED": "false",
        "ANONYMIZED_TELEMETRY": "FALSE",
        "REDIS_URL": f"redis://{redis}:6379/0",
        "CHROMA_HOST": chroma,
        "CHROMA_PORT": "8000",
    }
    # Pass only selected settings by environment variable name. No secrets in argv or reports.
    env = {**os.environ, **provider, **settings}
    options = [arg for key in (*provider, *settings) for arg in ("-e", key)]
    run_container(stack, network, api, image, "--network-alias", "zhiying",
                  "-p", "127.0.0.1::8000", *options, env=env)
    wait_http(f"{endpoint(api)}/health", api)
    run_container(stack, network, frontend, "nginx:alpine", "--network-alias", "frontend",
                  "-v", f"{ROOT.parent / 'frontend/dist'}:/usr/share/nginx/html:ro")
    config = ROOT / "config/nginx/web-gateway.conf"
    run_container(stack, network, gateway, "nginx:alpine", "-p", "127.0.0.1::80",
                  "-v", f"{config}:/etc/nginx/nginx.conf:ro")
    url = "http://" + docker("port", gateway, "80/tcp")
    wait_http(f"{url}/api/servicepilot/health", gateway)
    return url, api, (api, redis, chroma, gateway, frontend)


def pct(values, percentile):
    return round(sorted(values)[math.ceil(len(values) * percentile) - 1], 2) if values else None


def distribution(values):
    return {key: pct(values, level) for key, level in (("p50", .50), ("p95", .95), ("p99", .99), ("max", 1.0))}


def summarize(rows, seconds):
    succeeded = [row for row in rows if row["ok"]]
    requests_with_usage = [row["usage"] for row in rows if row.get("usage")]
    return {
        "requests": len(rows), "business_success": len(succeeded),
        "http": dict(Counter(str(row["http"]) for row in rows)),
        "errors": dict(Counter(row["error"] or "unspecified" for row in rows if not row["ok"])),
        "wall_seconds": round(seconds, 3),
        "successful_rps": round(len(succeeded) / seconds, 3),
        "all_response_ms": distribution([row["ms"] for row in rows]),
        "success_ms": distribution([row["ms"] for row in succeeded]),
        "sdk_calls": sum(usage["calls"] for usage in requests_with_usage),
        "sdk_errors": sum(usage["errors"] for usage in requests_with_usage),
        "usage_reported_calls": sum(usage["usage_reported_calls"] for usage in requests_with_usage),
        "tokens": {key: sum(usage[key] for usage in requests_with_usage) for key in TOKEN_FIELDS},
    }


def payload(case, conv):
    return {"user_id": "u1001", "conv_id": conv, "client_request_id": "turn-1", "message": case["question"]}


async def chat(client, body, case, index):
    started = time.perf_counter()
    try:
        response = await client.post("/chat", json=body)
        elapsed = (time.perf_counter() - started) * 1000
        try:
            reply = response.json()
        except ValueError:
            reply = {}
        if not isinstance(reply, dict):
            reply = {}
        ok = response.status_code == 200 and reply.get("status") == "success" and bool(reply.get("response"))
        return {
            "index": index, "case": case, "http": response.status_code,
            "ok": ok, "ms": round(elapsed, 3),
            "error": None if ok else reply.get("error_code") or f"http_{response.status_code}",
            "result": reply, "usage": reply.get("performance", {}).get("llm"),
        }
    except httpx.RequestError as error:
        return {"index": index, "case": case, "http": None, "ok": False,
                "ms": round((time.perf_counter() - started) * 1000, 3), "error": type(error).__name__, "result": {}}


async def round_of_chat(client, requests, concurrency):
    queue = iter(enumerate(requests))

    async def worker():
        rows = []
        for index, (case, body) in queue:
            rows.append(await chat(client, body, case, index))
        return rows

    started = time.perf_counter()
    groups = await asyncio.gather(*(worker() for _ in range(concurrency)))
    return sorted((row for group in groups for row in group), key=lambda row: row["index"]), time.perf_counter() - started


async def attach_chat_checks(client, rows, cases):
    async def check(row, gate):
        async with gate:
            reply = row["result"]
            calls = []
            if reply.get("request_id"):
                trace = await client.get(f"/trace/tool/{reply['request_id']}")
                row["trace_http"] = trace.status_code
                if trace.is_success:
                    calls = trace.json().get("trace", {}).get("tool_calls", [])
            row["tool_calls"] = calls
            row["checks"] = score(cases[row["case"]], reply, calls, row["http"])
            roles = {"login": {"technical"}, "ledger": {"billing"}, "login-and-ledger": {"technical", "billing"},
                     "access-and-ledger": {"technical", "billing"}}
            row["route_matches"] = set(reply.get("agent_types", [])) == roles[row["case"]]

    gate = asyncio.Semaphore(4)
    await asyncio.gather(*(check(row, gate) for row in rows))
    return {
        "auto_passes": sum(row["checks"]["passed"] for row in rows),
        "route_matches": sum(row["route_matches"] for row in rows),
        "facts_hit": sum(sum(row["checks"]["facts"].values()) for row in rows),
        "facts_total": sum(len(row["checks"]["facts"]) for row in rows),
        "tools_hit": sum(sum(row["checks"]["tools"]) for row in rows),
        "tools_total": sum(len(row["checks"]["tools"]) for row in rows),
        "by_case_ms": {key: distribution([row["ms"] for row in rows if row["case"] == key and row["ok"]])
                       for key in cases},
    }


async def verify_replay(client, api, prefix, other_token):
    body = payload({"question": "确认提交退款核验 ORD-20261024"}, f"{prefix}-same-conv")
    transport = [("confirm", body)] * 8
    rows, elapsed = await round_of_chat(client, transport, 8)
    reply = rows[0]["result"]
    history = await client.get("/conversation/history", params={"conv_id": body["conv_id"]})
    different = await client.post("/chat", json={**body, "message": "换一条消息"})
    other = await client.get("/conversation/history", params={"conv_id": body["conv_id"]},
                             headers={"Authorization": f"Bearer {other_token}"})
    separate = await chat(client, {**body, "conv_id": f"{prefix}-separate-conv"}, "confirm", 0)
    count = docker("exec", api, "python", "-c",
                   "import sqlite3; db=sqlite3.connect('file:/app/data/sandbox/business.sqlite3?mode=ro', uri=True); "
                   "print(db.execute('select count(*) from refund_reviews').fetchone()[0])")
    history_rows = history.json().get("messages", [])
    verified = {
        "all_eight_ok": all(row["ok"] for row in rows),
        "identical_receipts": bool(reply) and all(row["result"] == reply for row in rows),
        "one_turn": [(item["role"], item["content"]) for item in history_rows] ==
                    [("user", body["message"]), ("assistant", reply.get("response"))],
        "different_message_http": different.status_code,
        "other_user_cannot_read": other.is_success and not other.json().get("messages"),
        "separate_conversation_ok": separate["ok"],
        "sqlite_refund_reviews": int(count),
    }
    print("Concurrent write checks", verified, flush=True)
    return {"checks": verified, "summary": summarize(rows, elapsed), "rows": rows, "separate": separate}


async def observe_sse(client, body):
    started = time.perf_counter()
    events = []
    pending = None
    final = {}
    async with client.stream("POST", "/chat/stream", json=body) as response:
        headers_ms = round((time.perf_counter() - started) * 1000, 2)
        async for line in response.aiter_lines():
            if line.startswith("event: "):
                pending = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                events.append({"event": pending, "stage": data.get("step"),
                               "ms": round((time.perf_counter() - started) * 1000, 2)})
                if pending in {"final", "error"}:
                    final = data
    return {"http": response.status_code, "headers_ms": headers_ms, "events": events, "final": final}


async def warm_search(client, seconds):
    queries = ("登录 401 Token 过期", "访问 HTTP 403 租户权限", "企业重复扣款 预授权冻结", "如何创建退款核验")
    expected = {}
    warmup = []
    for query in queries:
        cold = await client.post("/search", params={"query": query, "top_k": 3})
        hot = await client.post("/search", params={"query": query, "top_k": 3})
        cold.raise_for_status()
        hot.raise_for_status()
        first, second = cold.json(), hot.json()
        assert first["success"] and second["success"] and second["cached"] and second["results"]
        expected[query] = [row["chunk_id"] for row in second["results"]]
        warmup.append({"query": query, "initial_cached": first["cached"], "initial_reranked": first["reranked"]})
    concurrency = 16
    started = time.perf_counter()
    deadline = started + seconds

    async def worker(worker_id):
        rows = []
        while time.perf_counter() < deadline:
            query = queries[(worker_id + len(rows)) % len(queries)]
            begin = time.perf_counter()
            http, ok, error, cached = None, False, None, False
            try:
                response = await client.post("/search", params={"query": query, "top_k": 3})
                http = response.status_code
                if response.is_success:
                    reply = response.json()
                    cached = reply["cached"]
                    ok = bool(reply["success"] and cached
                              and [row["chunk_id"] for row in reply["results"]] == expected[query])
                if not ok:
                    error = "result_mismatch_or_cache_miss" if response.is_success else f"http_{http}"
            except (httpx.RequestError, ValueError, KeyError) as exc:
                error = type(exc).__name__
            rows.append({"query": query, "ok": ok, "http": http, "cached": cached, "error": error,
                         "ms": round((time.perf_counter() - begin) * 1000, 3)})
        return rows

    groups = await asyncio.gather(*(worker(i) for i in range(concurrency)))
    elapsed = time.perf_counter() - started
    rows = [row for group in groups for row in group]
    return {"concurrency": concurrency, "warmup": warmup, "summary": summarize(rows, elapsed), "rows": rows}


async def verify_search_revisions(client):
    from evaluate_chat_pairs import verify_shared_knowledge
    # The paired suite tests a second worker. Here we use the production API through Nginx.
    def verify():
        with httpx.Client(base_url=client.base_url, headers=client.headers, trust_env=False, timeout=60) as sync_client:
            return verify_shared_knowledge(sync_client, str(client.base_url).rstrip("/"), str(client.base_url).rstrip("/"))
    return await asyncio.to_thread(verify)


async def run(args, report, base_url, api, prefix, token, other_token):
    async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=65) as gateway:
        home = await gateway.get("/")
        assets = home.text.split('src="')
        entry = next((x.split('"')[0] for x in assets if x.startswith("/assets/")), None)
        bundle = await gateway.get(entry) if entry else None
        legacy = await gateway.get("/api/zhiying/health")
        report["gateway_smoke"] = {"home_http": home.status_code, "bundle_http": bundle.status_code if bundle else None,
                                   "legacy_health_http": legacy.status_code}
    async with httpx.AsyncClient(base_url=base_url + "/api/servicepilot", timeout=65, trust_env=False,
                                 headers={"Authorization": f"Bearer {token}"},
                                 limits=httpx.Limits(max_connections=32, max_keepalive_connections=32)) as client:
        health = await client.get("/health")
        health.raise_for_status()
        report["health"] = health.json()
        stats = await client.get("/knowledge/stats")
        stats.raise_for_status()
        report["knowledge"] = stats.json()
        cases = {case["id"]: case["turns"][0] for case in json.loads(SUITE.read_bytes())["cases"] if case["id"] in CASES}
        warm_jobs = [(case, payload(cases[case], f"{prefix}-warm-{case}")) for case in CASES]
        warm_rows, warm_elapsed = await round_of_chat(client, warm_jobs, 1)
        report["chat_warmup"] = {"summary": summarize(warm_rows, warm_elapsed), "rows": warm_rows}
        print("Real chat warmup", report["chat_warmup"]["summary"], flush=True)
        if any((row.get("usage") or {}).get("usage_reported_calls", 0) == 0 for row in warm_rows if row["ok"]) or not all(
                row["ok"] for row in warm_rows):
            raise RuntimeError("Real chat warmup failed or provider usage unavailable")

        order = list(CASES) * (args.count // len(CASES))
        random.Random(61125).shuffle(order)
        for concurrency in LEVELS:
            jobs = [(case, payload(cases[case], f"{prefix}-c{concurrency}-{i}")) for i, case in enumerate(order)]
            rows, seconds = await round_of_chat(client, jobs, concurrency)
            scenario = {"concurrency": concurrency, "summary": summarize(rows, seconds), "rows": rows}
            report["chat_scenarios"].append(scenario)
            scenario["summary"].update(await attach_chat_checks(client, rows, cases))
            print("Real chat", concurrency, scenario["summary"], flush=True)

        report["sse"] = await observe_sse(client, payload(cases["login-and-ledger"], f"{prefix}-sse"))
        print("SSE", report["sse"]["events"], flush=True)
        report["idempotency"] = await verify_replay(client, api, prefix, other_token)
        report["warm_search"] = await warm_search(client, args.search_seconds)
        print("Cached search", report["warm_search"]["summary"], flush=True)
        report["knowledge_revision_smoke"] = await verify_search_revisions(client)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--provider-env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=24)
    parser.add_argument("--search-seconds", type=int, default=25)
    args = parser.parse_args()
    if args.output.exists() or args.count < 8 or args.count % len(CASES) or not 1 <= args.search_seconds <= 90:
        parser.error("Use a new output path, request counts divisible by four, and 1–90 seconds of cached search")
    if not (ROOT.parent / "frontend/dist/index.html").is_file():
        parser.error("Build the Vue workbench first: run npm ci and npm run build in frontend/")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    provider = provider_from(args.provider_env)
    prefix = "sp-resume-" + secrets.token_hex(4)
    token, other_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    report = {
        "run_id": prefix, "started_utc": datetime.now(timezone.utc).isoformat(),
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "image_id": docker("image", "inspect", "--format", "{{.Id}}", args.image),
        "dependency_images": {tag: docker("image", "inspect", "--format", "{{.Id}}", tag)
                              for tag in ("redis:7-alpine", "chromadb/chroma:0.5.23", "nginx:alpine")},
        "docker_vm": docker("info", "--format", "{{.OSType}} {{.Architecture}} {{.ServerVersion}} CPU={{.NCPU}} RAM={{.MemTotal}}"),
        "demo_knowledge_sha256": hashlib.sha256((ROOT / "data/demo_docs/sample_knowledge.json").read_bytes()).hexdigest(),
        "suite_sha256": hashlib.sha256(SUITE.read_bytes()).hexdigest(),
        "model": provider["ANTHROPIC_MODEL"], "uvicorn_workers": 1,
        "model_scope": "real Messages API; local ngram intent vector, fast path off; external MCP off",
        "load_scope": f"closed-loop {platform.system()} HTTP client via Docker Nginx; no retries client-side; unique conversations per live chat; trace checks after timing",
        "latency_method": "nearest-rank; success latency and all responses both recorded",
        "chat_scenarios": [],
    }
    print("Starting live load", prefix, flush=True)
    try:
        with ExitStack() as stack:
            url, api, names = start_stack(stack, prefix, args.image, provider, token, other_token)
            asyncio.run(run(args, report, url, api, prefix, token, other_token))
            report["resource_snapshot_post_run"] = [
                json.loads(line) for line in docker("stats", "--no-stream", "--format", "{{json .}}", *names).splitlines()
            ]
        report["status"] = "completed"
    except BaseException as error:
        report.update(status="interrupted", error_type=type(error).__name__)
        raise
    finally:
        report["finished_utc"] = datetime.now(timezone.utc).isoformat()
        write_json(args.output, report)


if __name__ == "__main__":
    main()
