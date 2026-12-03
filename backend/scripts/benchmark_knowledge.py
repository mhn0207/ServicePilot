"""Compare two production lexical paths with identical queries, embeddings and Chroma."""
import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import platform
import random
import secrets
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path

import chromadb
from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2
from redis.asyncio import Redis

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from evaluate_chat_pairs import docker, endpoint, run_container, wait_http
from core.knowledge_revision import KnowledgeRevision
from evaluation.experiments import load_suite
from evaluation.retrieval import build_snapshot
from tooling.knowledge_base import KnowledgeBase
from tooling.knowledge_chunks import content_version
from tooling.knowledge_documents import chunk_storage_id
from tooling.knowledge_publications import PublicationJournal

SUITE = ROOT / "evaluation/corpora/public_zh_expanded.v1/suite.json"
SEED = 61125
TOP_K = 3
CONCURRENCIES = (1, 4)
ROUNDS = 3
PATHS = ("contains_scan", "revision_index")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def extra_chunks(count):
    if count == 0:
        return []
    templates = json.loads((SUITE.parent / "distractors.json").read_bytes())
    docs = []
    for index in range(count):
        template = templates[index % len(templates)]
        docs.append({
            "document_id": f"lexical-bench:{index:05d}",
            "title": f'{template["title"]} · 合成规程 {index:05d}',
            "content": f'{template["scope"]}。{template["rule"]} 本地压测合成记录编号 {index:05d}。',
        })
    return build_snapshot(docs).chunks


def load_pool(client, size, chunks_and_vectors, model):
    collection = client.create_collection(f"benchmark_{size}", embedding_function=model,
                                          metadata={"hnsw:space": "cosine"})
    groups = {}
    for chunk, _ in chunks_and_vectors[:size]:
        groups.setdefault(chunk.document_id, []).append(chunk)
    heads = {}
    for sequence, (key, group) in enumerate(groups.items(), start=2):
        group.sort(key=lambda chunk: chunk.chunk_index)
        doc = group[0]
        publication = content_version(json.dumps(
            [doc.title, doc.version, [chunk.content for chunk in group]], ensure_ascii=False))
        heads[key] = dict(document_id=key, edition=secrets.token_hex(16), sequence=sequence,
                          token=secrets.token_hex(16), publication=publication, version=doc.version,
                          total_chunks=len(group), title_hash=content_version(doc.title))
    for offset in range(0, size, 128):
        batch = chunks_and_vectors[offset:min(size, offset + 128)]
        collection.add(
            ids=[chunk_storage_id(chunk.document_id, heads[chunk.document_id]["publication"],
                                  chunk.chunk_index, heads[chunk.document_id]["edition"])
                 for chunk, _ in batch],
            documents=[chunk.content for chunk, _ in batch],
            embeddings=[vector for _, vector in batch],
            metadatas=[{"title": chunk.title, "document_id": chunk.document_id,
                        "version": chunk.version, "publication": heads[chunk.document_id]["publication"],
                        "edition": heads[chunk.document_id]["edition"],
                        "total_chunks": len(groups[chunk.document_id]), "chunk_index": chunk.chunk_index}
                       for chunk, _ in batch],
        )
    if collection.count() != size:
        raise RuntimeError("Unexpected collection count")
    # Bulk-load the same immutable records as a completed publication batch.
    # Seeding and embedding are outside the timed read path.
    journal = PublicationJournal(client.create_collection(f"{collection.name}_publications", embedding_function=None))
    records = [dict(kind="begin", sequence=1, token=secrets.token_hex(16)), *heads.values()]
    for offset in range(0, len(records), 128):
        batch = records[offset:offset + 128]
        journal.collection.add(ids=[str(row["sequence"]) for row in batch], embeddings=[[1.0]] * len(batch),
                               metadatas=batch)
    return collection, journal


class TimedKnowledgeBase(KnowledgeBase):
    def _published_search_rows(self, rows):
        start = time.perf_counter()
        visible = super()._published_search_rows(rows)
        self.timing.head_seconds += time.perf_counter() - start
        return visible


def percentiles(samples):
    ordered = sorted(samples)
    return {key: round(ordered[math.ceil(frac * len(ordered)) - 1], 3)
            for key, frac in (("p50_ms", .50), ("p95_ms", .95))}


async def measure_counts(kb, size, redis_url):
    timings = {}
    async with Redis.from_url(redis_url, decode_responses=True) as redis:
        revision = KnowledgeRevision(redis)
        if not await revision.current():
            raise RuntimeError("The isolated Redis revision service is unavailable")
        for path, provider in (("uncached", None), ("stable_revision", revision.current)):
            kb._revision_provider = provider
            samples = []
            for _ in range(21):
                start = time.perf_counter()
                if await kb.doc_count_async() != size:
                    raise ValueError("Visible chunk count differs from the loaded pool")
                samples.append((time.perf_counter() - start) * 1000)
            timings[path] = {"first_ms": round(samples[0], 3), **percentiles(samples[1:]), "samples": 20}
    kb._revision_provider = None
    return timings


def measure(collection, journal, size, cases, output, rounds, concurrencies, redis_url):
    # Both paths use the same current production method. Passing no revision selects the original Chroma predicate.
    kb = TimedKnowledgeBase.__new__(TimedKnowledgeBase)
    kb._collection = collection
    kb._journal = journal
    kb.timing = threading.local()
    output["count_runs"].append({"chunks": size, **asyncio.run(measure_counts(kb, size, redis_url))})
    revision = f"benchmark-r{size}"

    def query(case, path, rnd):
        kb.timing.head_seconds = 0
        start = time.perf_counter_ns()
        results = kb.search(case.turns[-1], TOP_K, revision=revision if path == "revision_index" else None)
        if not results:
            raise RuntimeError("Missing expected retrieval results")
        ms = (time.perf_counter_ns() - start) / 1e6
        ranked = [item["chunk_id"] for item in results]
        first_hit = min((rank for rank, key in enumerate(ranked, 1)
                         if any(key in group.acceptable_chunk_ids for group in case.evidence_groups)), default=0)
        recalled = sum(bool(set(ranked).intersection(group.acceptable_chunk_ids)) for group in case.evidence_groups)
        return {"case": case.id, "split": case.split, "round": rnd, "ms": ms, "ranked": ranked,
                "visibility_ms": kb.timing.head_seconds * 1000,
                "eligible": case.eligible, "first_hit": first_hit, "groups_recalled": recalled,
                "groups_expected": len(case.evidence_groups)}

    cold_start = time.perf_counter_ns()
    index = kb._sync_lexical_index(revision)
    cold_ms = (time.perf_counter_ns() - cold_start) / 1e6
    if not index or index.revision != revision:
        raise RuntimeError("Revision index did not build")
    for concurrency in concurrencies:
        rows = {path: [] for path in PATHS}
        seconds = {path: 0.0 for path in PATHS}
        with ThreadPoolExecutor(max_workers=concurrency) as workers:
            for rnd in range(rounds + 1):
                order = list(cases)
                random.Random(SEED + rnd).shuffle(order)
                for path in PATHS if rnd % 2 else reversed(PATHS):
                    start = time.perf_counter()
                    batch = list(workers.map(lambda case: query(case, path, rnd), order))
                    if rnd:
                        seconds[path] += time.perf_counter() - start
                        rows[path].extend(batch)
        if kb._lexical_index is not index:
            raise RuntimeError("The timed index was not warm and stable")
        for path in PATHS:
            selected = rows[path]
            eligible = [row for row in selected if row["eligible"]]
            group_count = sum(row["groups_expected"] for row in eligible)
            latency = sorted(row["ms"] for row in selected)
            summary = {
                "queries": len(selected),
                "publication_check": percentiles([row["visibility_ms"] for row in selected]),
                "p50_ms": round(latency[math.ceil(.50 * len(latency)) - 1], 3),
                "p95_ms": round(latency[math.ceil(.95 * len(latency)) - 1], 3),
                "qps": round(len(selected) / seconds[path], 3),
                "evidence_eligible": len(eligible),
                "hit_count": sum(row["first_hit"] > 0 for row in eligible),
                "mrr": sum(1 / row["first_hit"] for row in eligible if row["first_hit"]) / len(eligible),
                "evidence_groups_recalled": sum(row["groups_recalled"] for row in eligible),
                "evidence_groups_expected": group_count,
                "macro_evidence_recall": sum(row["groups_recalled"] / row["groups_expected"]
                                             for row in eligible) / len(eligible),
            }
            output["runs"].append({"chunks": size, "concurrency": concurrency, "path": path,
                                   "index_initial_build_ms": round(cold_ms, 3) if path == "revision_index" else None,
                                   "summary": summary, "queries": selected})
            print(size, concurrency, path, summary, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pools", type=int, nargs="+", default=[120, 1000, 5000])
    parser.add_argument("--rounds", type=int, default=ROUNDS)
    parser.add_argument("--concurrency", type=int, nargs="+", default=list(CONCURRENCIES))
    args = parser.parse_args()
    if args.output.exists() or sorted(set(args.pools)) != args.pools:
        parser.error("Use a new output path and increasing unique pool sizes")
    if args.rounds < 1 or any(not 1 <= c <= 8 for c in args.concurrency):
        parser.error("Use positive rounds and concurrency between 1 and 8")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    manifest, snapshot, dataset, _ = load_suite(SUITE)
    if args.pools[0] < len(snapshot.chunks) or args.pools[-1] > 5000:
        parser.error("Pool sizes range from the frozen snapshot to 5000 chunks")
    model = ONNXMiniLM_L6_V2()
    onnx = model.DOWNLOAD_PATH / "onnx" / "model.onnx"
    if not onnx.is_file():
        raise RuntimeError("The local ONNX model cache is required")
    model._download_model_if_not_exists = lambda: None
    result = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "mode": f"{platform.system()} Python client / Docker Chroma HTTP / real cached MiniLM ONNX",
        "chroma_server_image": docker("image", "inspect", "--format", "{{.Id}}", "chromadb/chroma:0.5.23"),
        "chroma_client_version": chromadb.__version__,
        "python": platform.python_version(), "platform": platform.platform(),
        "onnxruntime": version("onnxruntime"), "logical_cpus": os.cpu_count(),
        "code_sha256": {name: sha256(ROOT / path / name) for path, name in
                        (("tooling", "knowledge_base.py"), ("tooling", "knowledge_publications.py"),
                         ("tooling", "knowledge_documents.py"), ("tooling", "lexical_index.py"),
                         ("tooling", "retrieval_ranking.py"), ("scripts", "benchmark_knowledge.py"))},
        "onnx_sha256": sha256(onnx), "suite_freeze": manifest["freeze_hash"],
        "knowledge_sha256": snapshot.knowledge_hash, "dataset_sha256": dataset.dataset_hash,
        "query_count": len(dataset.cases), "rounds": args.rounds, "warmup_rounds": 1, "seed": SEED, "top_k": TOP_K,
        "contains_scan": "current method with revision=None, Chroma where_document and full BM25/fusion",
        "revision_index": "current method with a stable revision, in-process inverted index and 200 candidate cap",
        "scope": "direct KnowledgeBase.search including embedding and Chroma HTTP; no app cache or LLM",
        "count_scope": "doc_count_async, stable revision from loopback Redis vs. a full Chroma metadata scan; no API gateway",
        "runs": [], "count_runs": [],
    }
    try:
        chunks = list(snapshot.chunks) + list(extra_chunks(args.pools[-1] - len(snapshot.chunks)))
        embeddings = []
        for offset in range(0, len(chunks), 64):
            batch = chunks[offset:offset + 64]
            embeddings.extend(zip(batch, model([chunk.content for chunk in batch]), strict=True))
            if offset % 1024 == 0:
                print(f"Embedded {len(embeddings)}/{len(chunks)} chunks", flush=True)
        with ExitStack() as stack:
            class FailOnRetrievalFallback(logging.Handler):
                def emit(self, record):
                    raise RuntimeError(record.getMessage())

            logger = logging.getLogger("tooling.knowledge_base")
            guard = FailOnRetrievalFallback(level=logging.WARNING)
            logger.addHandler(guard)
            stack.callback(logger.removeHandler, guard)
            name = "sp-lexical-" + secrets.token_hex(4)
            network = docker("network", "create", name)
            stack.callback(docker, "network", "rm", network, check=False)
            redis_name = name + "-redis"
            run_container(stack, network, redis_name, "redis:7-alpine", "-p", "127.0.0.1::6379")
            redis_url = "redis://" + docker("port", redis_name, "6379/tcp")
            run_container(stack, network, name, "chromadb/chroma:0.5.23",
                          "-p", "127.0.0.1::8000", "-e", "ANONYMIZED_TELEMETRY=FALSE")
            address = endpoint(name)
            wait_http(f"{address}/api/v1/heartbeat", name)
            os.environ["NO_PROXY"] = ",".join(filter(None, (os.getenv("NO_PROXY"), "127.0.0.1", "localhost")))
            client = chromadb.HttpClient(host="127.0.0.1", port=int(address.rsplit(":", 1)[1]),
                                         settings=chromadb.Settings(anonymized_telemetry=False))
            result["chroma_server_version"] = client.get_version()
            for size in args.pools:
                collection, journal = load_pool(client, size, embeddings, model)
                measure(collection, journal, size, dataset.cases, result, args.rounds, args.concurrency, redis_url)
                client.delete_collection(journal.collection.name)
                client.delete_collection(collection.name)
        result["status"] = "completed"
    except BaseException as error:
        result.update(status="interrupted", error_type=type(error).__name__)
        raise
    finally:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")


if __name__ == "__main__":
    main()
