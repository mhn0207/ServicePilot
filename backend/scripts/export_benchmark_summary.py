"""Export aggregate, shareable measurements from a completed benchmark run."""
import argparse
import hashlib
import json
from pathlib import Path


def export(source):
    raw = source.read_bytes()
    result = json.loads(raw)
    if result["status"] != "completed":
        raise ValueError("Only completed benchmarks can be exported")
    report = {"raw_sha256": hashlib.sha256(raw).hexdigest(), "commit": result["commit"]}
    if "chat_scenarios" in result:
        for key in ("model", "uvicorn_workers", "load_scope", "latency_method", "image_id",
                    "suite_sha256", "demo_knowledge_sha256", "started_utc"):
            report[key] = result[key]
        report["runs"] = [{"concurrency": run["concurrency"], "summary": run["summary"]}
                          for run in result["chat_scenarios"]]
        report["receipt_checks"] = result["idempotency"]["checks"]
    else:
        for key in ("suite_freeze", "knowledge_sha256", "dataset_sha256", "code_sha256",
                    "onnx_sha256", "chroma_client_version", "chroma_server_version", "python",
                    "top_k", "rounds", "query_count", "seed", "scope", "count_scope", "count_runs"):
            if key in result:
                report[key] = result[key]
        report["runs"] = [{key: run[key] for key in ("chunks", "concurrency", "path",
                                                     "index_initial_build_ms", "summary")}
                          for run in result["runs"]]
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    summary = export(args.source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
