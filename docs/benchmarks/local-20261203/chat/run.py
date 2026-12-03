"""Four frozen cases at concurrency one and four; use a new output directory per run."""
import argparse
import asyncio
import hashlib
import json
import platform
import secrets
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[4]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND / "scripts"))
import benchmark_chat_http as bench


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_new(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(obj, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def app_fingerprint(container):
    folders = ["agents", "api", "core", "evaluation", "memory", "monitor", "skills", "tooling", "data/demo_docs"]
    paths = subprocess.check_output(["git", "ls-files", "--", *folders, "requirements.txt"], cwd=BACKEND, text=True).splitlines()
    manifest = {path: sha((BACKEND / path).read_bytes().replace(b"\r\n", b"\n")) for path in paths}
    script = ("import hashlib,json,pathlib,sys; "
              "print(json.dumps({p:hashlib.sha256(pathlib.Path(p).read_bytes().replace(b'\\r\\n',b'\\n')).hexdigest() "
              "for p in json.load(sys.stdin)}))")
    result = subprocess.check_output(["docker", "exec", "-i", container, "python", "-c", script],
                                     input=json.dumps(paths), text=True, encoding="utf-8")
    if json.loads(result) != manifest:
        raise RuntimeError("Application source differs between host and container")
    return {"files_checked": len(paths), "normalized_sha256_manifest": sha(json.dumps(manifest, sort_keys=True).encode())}


async def model_totals(client):
    response = await client.get("/monitor")
    response.raise_for_status()
    stages = response.json()["llm_usage"]["by_stage"]
    return sum(row["calls"] for row in stages.values())


async def measure(client, api, prefix, other_token, raw, result):
    cases = {case["id"]: case["turns"][0] for case in json.loads(bench.SUITE.read_bytes())["cases"]
             if case["id"] in bench.CASES}
    health = await client.get("/health")
    health.raise_for_status()
    raw["health"] = health.json()
    for level in [1, 4]:
        jobs = [(case, bench.payload(cases[case], f"{prefix}-c{level}-{case}")) for case in bench.CASES]
        rows, elapsed = await bench.round_of_chat(client, jobs, level)
        group = {"concurrency": level, "elapsed_s": elapsed, "rows": rows}
        raw.setdefault("groups", []).append(group)
        checks = await bench.attach_chat_checks(client, rows, cases)
        fresh = bench.summarize(rows, elapsed)
        print(f"fresh c{level}: HTTP={fresh['http']}, usage_calls={fresh['usage_reported_calls']}", flush=True)
        if not any((row.get("usage") or {}).get("usage_reported_calls", 0) for row in rows):
            raise RuntimeError("No provider-reported usage in this group")
        before = await model_totals(client)
        copies, elapsed = await bench.round_of_chat(client, jobs, level)
        after = await model_totals(client)
        group.update(replays=copies, replay_elapsed_s=elapsed)
        history_ok = []
        for (_, payload), row in zip(jobs, rows):
            history = await client.get("/conversation/history", params={"conv_id": payload["conv_id"]})
            history.raise_for_status()
            history_ok.append([(item["role"], item["content"]) for item in history.json()["messages"]]
                              == [("user", payload["message"]), ("assistant", row["result"].get("response"))])
        group_result = {
            "concurrency": level, "fresh": fresh, "quality": checks,
            "semantic_passes_per_second": round(checks["auto_passes"] / group["elapsed_s"], 3),
            "replay_latency_ms": bench.distribution([r["ms"] for r in copies]),
            "committed_one_turn": sum(history_ok), "replay_process_sdk_calls_delta": after - before,
            "rows": [],
        }
        for row, copy in zip(rows, copies):
            group_result["rows"].append({
                "case": row["case"], "http": row["http"], "status": row["result"].get("status"),
                "fresh_ms": row["ms"], "replay_ms": copy["ms"], "replay_http": copy["http"],
                "same_body": copy["ok"] and copy["result"] == row["result"], "route_matches": row["route_matches"],
                "checks": row["checks"], "tools": [t.get("tool_name") for t in row["tool_calls"]],
                "sdk_usage": row["usage"],
            })
        result["groups"].append(group_result)
    replay = await bench.verify_replay(client, api, prefix, other_token)
    raw["inflight"] = replay
    result["inflight"] = {
        "checks": replay["checks"], "http": replay["summary"]["http"],
        "wall_s": replay["summary"]["wall_seconds"], "ms": [r["ms"] for r in replay["rows"]],
        "scope": "Eight simultaneous identical synthetic refund-review requests, followed by the repository's conflict, isolation and separate-conversation checks",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--provider-env", required=True, type=Path)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    args = parser.parse_args()
    if args.raw.exists() or args.summary.exists():
        parser.error("Use unused output paths")
    settings = bench.provider_from(args.provider_env)
    prefix = "sp-chat-proof-" + secrets.token_hex(4)
    token, other = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    result = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "started_utc": datetime.now(timezone.utc).isoformat(), "run": prefix, "model": settings["ANTHROPIC_MODEL"],
        "client": platform.platform(), "python": platform.python_version(),
        "docker_vm": bench.docker("info", "--format", "{{.OSType}} {{.Architecture}} Docker={{.ServerVersion}} CPU={{.NCPU}} RAM={{.MemTotal}}"),
        "images": {tag: bench.docker("image", "inspect", "--format", "{{.Id}}", tag) for tag in
                   (args.image, "chromadb/chroma:0.5.23", "redis:7-alpine", "nginx:alpine")},
        "suite_sha256": sha(bench.SUITE.read_bytes()), "groups": [],
        "protocol": "One local Nginx, one API worker, isolated Redis/Chroma/SQLite. Same ordered synthetic cases in new independent conversations at C1 then C4. No chat warm-up; prior calls can warm local/provider caches. One exact committed replay per original. Closed loop, no client retries. Milliseconds timed at HTTP client, before trace/scoring/history checks; nearest rank. Four observations per level; p95/p99 equal max.",
    }
    raw = {}

    async def run(url, api):
        async with httpx.AsyncClient(base_url=url + "/api/servicepilot", headers={"Authorization": f"Bearer {token}"},
                                     trust_env=False, timeout=65) as client:
            await measure(client, api, prefix, other, raw, result)

    try:
        with ExitStack() as stack:
            url, api, _ = bench.start_stack(stack, prefix, args.image, settings, token, other)
            result["runtime_files"] = app_fingerprint(api)
            print("Isolated gateway and current source verified; beginning chat requests", flush=True)
            asyncio.run(run(url, api))
        result["status"] = "completed"
    except Exception as exc:
        result.update(status="interrupted", error_type=type(exc).__name__)
        raise
    finally:
        result["finished_utc"] = datetime.now(timezone.utc).isoformat()
        write_new(args.raw, raw)
        result["raw_sha256"] = sha(args.raw.read_bytes())
        write_new(args.summary, result)


if __name__ == "__main__":
    main()
