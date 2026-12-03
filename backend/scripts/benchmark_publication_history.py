"""Time the production latest-publication lookup against one isolated Chroma journal."""
import argparse
import hashlib
import json
import os
import platform
import random
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import chromadb

from benchmark_knowledge import percentiles
from evaluate_chat_pairs import ROOT, docker, endpoint, run_container, wait_http
from tooling.knowledge_publications import PublicationJournal


DEPTHS = (1, 10, 50)
DOCUMENTS = 32
ROUNDS = 30
SEED = 1203
IMAGE = "chromadb/chroma:0.5.23"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def seed(collection):
    """Populate disjoint document cohorts in a single journal shared by all conditions."""
    rows = []
    expected = {depth: {} for depth in DEPTHS}
    for version in range(1, max(DEPTHS) + 1):
        for slot in range(DOCUMENTS):
            for depth in DEPTHS:
                if version > depth:
                    continue
                key = digest(f"document-{depth}-{slot}")
                sequence = len(rows) + 1
                rows.append(dict(kind="begin", sequence=sequence, token=digest(str(sequence))[:32]))
                sequence += 1
                publication = digest(f"{key}-{version}")
                rows.append(dict(document_id=key, sequence=sequence, token=digest(str(sequence))[:32],
                                 version=publication, publication=publication, total_chunks=1,
                                 title_hash=digest(key), edition=publication[:32]))
                expected[depth][key] = sequence
    for start in range(0, len(rows), 128):
        batch = rows[start:start + 128]
        collection.add(ids=[str(row["sequence"]) for row in batch], embeddings=[[1.0]] * len(batch),
                       metadatas=batch)
    if collection.count() != len(rows):
        raise ValueError("Incomplete journal fixture")
    return expected


def measure(client):
    collection = client.create_collection("publication_history", embedding_function=None)
    expected = seed(collection)
    journal = PublicationJournal(collection)
    samples = {depth: [] for depth in DEPTHS}
    reads = {}
    for depth, latest in expected.items():
        # Inspect the same storage predicate outside the timed production call.
        rows = collection.get(where={"document_id": {"$in": sorted(latest)}}, include=["metadatas"])
        reads[depth] = len(rows["ids"])
        if reads[depth] != depth * DOCUMENTS:
            raise ValueError("Unexpected number of matched journal rows")

    rng = random.Random(SEED)
    for round_index in range(ROUNDS + 1):
        order = list(DEPTHS)
        rng.shuffle(order)
        for depth in order:
            latest = expected[depth]
            start = time.perf_counter_ns()
            heads = journal.heads(latest)
            elapsed_ms = (time.perf_counter_ns() - start) / 1e6
            if {key: row["sequence"] for key, row in heads.items()} != latest:
                raise ValueError("Incorrect latest publication sequence")
            if round_index:
                samples[depth].append(round(elapsed_ms, 4))
    return [dict(versions=depth, returned_heads=DOCUMENTS, storage_rows=reads[depth],
                 samples_ms=samples[depth], **percentiles(samples[depth])) for depth in DEPTHS]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output path")
    name = "sp-history-" + uuid4().hex[:10]
    with ExitStack() as stack:
        network = docker("network", "create", name)
        stack.callback(docker, "network", "rm", network, check=False)
        run_container(stack, network, name, IMAGE, "-p", "127.0.0.1::8000", "-e", "ANONYMIZED_TELEMETRY=FALSE")
        url = endpoint(name)
        wait_http(f"{url}/api/v1/heartbeat", name)
        os.environ["NO_PROXY"] = ",".join(filter(None, (os.getenv("NO_PROXY"), "127.0.0.1", "localhost")))
        client = chromadb.HttpClient(host="127.0.0.1", port=int(url.rsplit(":", 1)[1]),
                                     settings=chromadb.Settings(anonymized_telemetry=False))
        report = dict(commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                      script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                      python=platform.python_version(), platform=platform.platform(),
                      chroma_server=client.get_version(), chroma_image=docker("image", "inspect", "--format", "{{.Id}}", IMAGE),
                      rounds=ROUNDS, warmup_rounds=1, seed=SEED, concurrency=1,
                      scope="PublicationJournal.heads, Windows to loopback Docker Chroma HTTP, 32 document IDs",
                      runs=measure(client))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
    for row in report["runs"]:
        print({key: value for key, value in row.items() if key != "samples_ms"})


if __name__ == "__main__":
    main()
