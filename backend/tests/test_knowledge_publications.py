import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import threading
from unittest.mock import AsyncMock

import chromadb
import fakeredis.aioredis
import httpx
from fastapi import HTTPException
import pytest

from api import main as api
from core import knowledge_revision
from core.concurrency import LeaseLostError
from tooling.knowledge_base import KnowledgeBase
from tooling.knowledge_chunks import content_version, document_identity
from tooling.knowledge_documents import DocumentMissing
from tooling.knowledge_publications import PublicationJournal
from tooling.tool_manager import MCPToolManager, Tool


class FixedEmbedding:
    def __call__(self, input):
        return [[1., 0.] for _ in input]


@pytest.fixture
def workers(tmp_path):
    client = chromadb.PersistentClient(path=str(tmp_path), settings=chromadb.Settings(anonymized_telemetry=False))
    def worker():
        kb = KnowledgeBase.__new__(KnowledgeBase)
        kb._client = client
        kb._collection = client.get_or_create_collection("test_knowledge", embedding_function=FixedEmbedding())
        kb._journal = PublicationJournal(client.get_or_create_collection("test_publications", embedding_function=None))
        kb._write_lock = threading.RLock()
        return kb
    return worker


def test_real_chroma_add_only_one_contender_can_publish(workers):
    journals = [workers()._journal for _ in range(2)]
    start = threading.Barrier(2)
    def compete(writer):
        start.wait(5)
        try:
            writer.append(0, {"kind": "begin"})
            return True
        except LeaseLostError:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, journals)) == [False, True]
    assert journals[0].collection.count() == 1
    assert journals[0].begin_initial_seed() is None


def test_document_details_retry_when_chunks_and_publication_reads_straddle_an_update(workers, monkeypatch):
    reader, writer = workers(), workers()
    document = dict(title="policy", content="policy before update")
    writer.add_documents([document])
    preview, = reader.list_documents()["documents"]
    document_id = preview["document_id"]
    assert reader.get_document(document_id)["chunks"][0]["content"] == document["content"]
    read = reader._document_rows

    def publish_after_read(*args, **kwargs):
        old_rows = read(*args, **kwargs)
        monkeypatch.setattr(reader, "_document_rows", read)
        writer.add_documents([dict(document, content="policy after update")])
        return old_rows

    monkeypatch.setattr(reader, "_document_rows", publish_after_read)
    during = reader.get_document(document_id)
    assert during["deletable"] and during["chunks"][0]["content"] == "policy after update"
    assert during == reader.get_document(document_id)


@pytest.mark.asyncio
async def test_enterprise_customers_search_published_knowledge_but_cannot_manage_it(workers, monkeypatch):
    users = {name * 24: {"user_id": name, "role": role}
             for name, role in (("a", "admin"), ("b", "user"), ("c", "user"))}
    monkeypatch.setenv("SERVICEPILOT_API_TOKENS", json.dumps(users))
    kb = workers()
    manager = MCPToolManager("test")
    manager.rewrite_query = AsyncMock(return_value=["returns"])
    manager.register(Tool("knowledge_search", "", kb.search_handler, {}, cache_ttl=30))
    monkeypatch.setattr(api, "_tool_manager", manager)
    admin, first, second = [{"Authorization": "Bearer " + token} for token in users]
    payload = {"documents": [{"title": "returns", "content": "Returns are accepted within ten days."}]}
    search_params = {"query": "returns", "top_k": 1}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as http:
            assert (await http.post("/search", params=search_params)).status_code == 401
            assert (await http.post("/knowledge/add", headers=first, json=payload)).status_code == 403
            assert (await http.post("/knowledge/add", headers=admin, json=payload)).status_code == 200
            for customer in (first, second):
                response = await http.post("/search", headers=customer, params=search_params)
                assert response.status_code == 200 and response.json()["success"]
                hit, = response.json()["results"]
                assert hit["content"] == payload["documents"][0]["content"]
                assert (await http.get("/knowledge/documents", headers=customer)).status_code == 403
    finally:
        await manager._client.close()


@pytest.mark.asyncio
async def test_deleting_last_document_returns_successful_empty_search(workers, monkeypatch):
    writer, reader = workers(), workers()
    manager = MCPToolManager("test")
    manager.rewrite_query = AsyncMock(return_value=["policy", "terms"])
    monkeypatch.setattr(api, "_tool_manager", manager)
    try:
        async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
            revision = knowledge_revision.KnowledgeRevision(redis)
            manager.register(Tool("knowledge_search", "", reader.search_handler, {},
                                  cache_ttl=30, cache_epoch=revision.current))
            async with revision.mutation():
                writer.add_documents([{"title": "policy", "content": "current terms"}])
            hit, = (await api.search("policy", 5))["results"]
            assert (await api.search("policy", 5))["cached"]
            preview = writer.get_document(hit["document_id"])
            async with revision.mutation():
                writer.delete_document(preview["document_id"], preview["version"])
            empty = await api.search("policy", 5)
            assert empty["success"] and empty["results"] == [] and not empty["cached"]
            assert (await api.search("policy", 5))["cached"]
    finally:
        await manager._client.close()


@pytest.mark.asyncio
async def test_conflicting_storage_claim_keeps_reads_uncached_until_next_commit():
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        revision = knowledge_revision.KnowledgeRevision(redis)
        with pytest.raises(LeaseLostError):
            async with revision.mutation():
                raise LeaseLostError("prior write won the slot")
        assert await revision.current() is None
        async with revision.mutation():
            pass
        assert await revision.current() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["publish_timeout", "next_claim_timeout", "revoke_timeout"])
async def test_late_publication_cannot_cache_old_policy_under_new_revision(workers, monkeypatch, failure):
    writer, reader = workers(), workers()
    original = {"title": "policy", "content": "policy old terms"}
    writer.add_documents([original])
    query = "policy"
    add = writer._journal.collection.add
    delayed_writes = []
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()

    def delay_publication(**kwargs):
        record = kwargs["metadatas"][0]
        if failure == "revoke_timeout":
            if record.get("document_id"):
                entered.set()
                assert resume.wait(10)
            if record.get("kind") == "cancel":
                raise TimeoutError("test: storage did not confirm cancellation")
        elif record.get("document_id"):
            delayed_writes.append(partial(add, **kwargs))
            raise TimeoutError("test: storage accepted the request but has not committed")
        return add(**kwargs)

    def publish():
        try:
            return writer.add_documents([dict(original, content="policy new terms")])
        finally:
            finished.set()

    monkeypatch.setattr(writer._journal.collection, "add", delay_publication)
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        if failure == "revoke_timeout":
            monkeypatch.setattr(knowledge_revision, "redis_lease", partial(knowledge_revision.redis_lease, lease_s=.3))
            acquire = redis.lock

            def lock_with_renewal_failure(*args, **kwargs):
                lock = acquire(*args, **kwargs)
                extend = lock.extend

                async def extend_until_publish(*args, **kwargs):
                    return False if entered.is_set() else await extend(*args, **kwargs)

                lock.extend = extend_until_publish
                return lock

            monkeypatch.setattr(redis, "lock", lock_with_renewal_failure)
        writer_revision = knowledge_revision.KnowledgeRevision(redis, writer._journal.publication_token)
        reader_revision = knowledge_revision.KnowledgeRevision(redis, reader._journal.publication_token)
        reader._revision_provider = reader_revision.current
        monkeypatch.setattr(api, "_knowledge_revision", writer_revision)
        monkeypatch.setattr(api, "_tool_manager", None)
        monkeypatch.setattr(api, "_eval_tool_manager", None)
        manager = MCPToolManager("test", shared_cache=redis, cache_namespace="prod")
        manager.rewrite_query = AsyncMock(return_value=[query])
        manager.register(Tool("knowledge_search", "", reader.search_handler, {"type": "object"},
                              cache_ttl=300, cache_epoch=reader_revision.current))

        async def search():
            result = await manager.search_with_rewrite("knowledge_search", query, top_k=1)
            assert result.success
            return result.data[0]["content"], result.cached

        try:
            assert await search() == ("policy old terms", False)
            assert await search() == ("policy old terms", True)
            old_revision = await reader_revision.current()
            with pytest.raises(HTTPException) as timed_out:
                await api._knowledge_mutation(asyncio.to_thread, publish, kb=writer)
            assert timed_out.value.status_code == 503
            assert await reader_revision.current() is None
            assert await search() == ("policy old terms", False)

            if failure == "next_claim_timeout":
                def fail_claim():
                    raise TimeoutError("test: unable to claim a publication slot")

                with monkeypatch.context() as retry:
                    retry.setattr(writer._journal, "begin", fail_claim)
                    with pytest.raises(HTTPException) as claim_failed:
                        await api._knowledge_mutation(
                            writer.add_documents_async, [dict(original, content="failed retry")], kb=writer,
                        )
                assert claim_failed.value.status_code == 503
                assert await reader_revision.current() is None
                assert await search() == ("policy old terms", False)

            if failure == "revoke_timeout":
                resume.set()
                assert await asyncio.to_thread(finished.wait, 5)
            else:
                commit, = delayed_writes
                await asyncio.to_thread(commit)
            assert (await asyncio.to_thread(reader.search, query, 1, revision=None))[0]["content"] == "policy new terms"
            assert await search() == ("policy new terms", False)
            recovered = await reader_revision.current()
            assert recovered and recovered != old_revision
            assert await writer_revision.current() == recovered
            assert await search() == ("policy new terms", True)
        finally:
            resume.set()
            if entered.is_set():
                await asyncio.to_thread(finished.wait, 5)
            await manager._client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_op,second_op", [("add", "add"), ("delete", "add"), ("add", "delete")])
async def test_lost_redis_lease_cannot_publish_or_clean_up_newer_work(
        workers, monkeypatch, first_op, second_op):
    first, second = workers(), workers()
    original = {"title": "policy", "content": "original"}
    first.add_documents([original])
    preview, = first.list_documents()["documents"]
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
    append = first._journal.append
    def delayed_append(sequence, metadata):
        if not metadata.get("document_id"):
            return append(sequence, metadata)
        entered.set()
        assert resume.wait(10)
        return append(sequence, metadata)
    monkeypatch.setattr(first._journal, "append", delayed_append)
    operation_name = "add_documents" if first_op == "add" else "delete_document"
    operation = getattr(first, operation_name)
    def finish_worker(*args):
        try:
            return operation(*args)
        finally:
            finished.set()
    monkeypatch.setattr(first, operation_name, finish_worker)

    async def mutate(kb, op, value):
        if op == "add":
            return await api._knowledge_mutation(kb.add_documents_async, [dict(original, content=value)], kb=kb)
        return await api._knowledge_mutation(asyncio.to_thread, kb.delete_document,
                                             preview["document_id"], preview["version"], kb=kb)

    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        revision = knowledge_revision.KnowledgeRevision(redis)
        monkeypatch.setattr(api, "_knowledge_revision", revision)
        monkeypatch.setattr(knowledge_revision, "redis_lease", partial(knowledge_revision.redis_lease, lease_s=.3))
        acquire = redis.lock
        def first_lock_loses_renewal(*args, **kwargs):
            lock = acquire(*args, **kwargs)
            async def fail_renewal(*_, **__):
                return not entered.is_set()
            lock.extend = fail_renewal
            monkeypatch.setattr(redis, "lock", acquire)
            return lock
        monkeypatch.setattr(redis, "lock", first_lock_loses_renewal)
        pending = asyncio.create_task(mutate(first, first_op, "stale"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            with pytest.raises(HTTPException) as lost:
                await asyncio.wait_for(pending, 5)
            assert lost.value.status_code == 503
            assert await mutate(second, second_op, "winner") == 1
            revision_after_commit = await revision.current()
            resume.set()
            assert await asyncio.to_thread(finished.wait, 5)
            reader = workers()
            hits = reader.search("policy")
            assert [hit["content"] for hit in hits] == (["winner"] if second_op == "add" else [])
            assert await revision.current() == revision_after_commit
        finally:
            resume.set()
            await asyncio.gather(pending, return_exceptions=True)


def test_old_store_readable_then_tombstone_survives_failed_cleanup_and_retry(workers, monkeypatch):
    kb = workers()
    document_id = content_version(document_identity("policy"))
    old = {"document_id": document_id, "title": "policy", "version": content_version("original"),
           "chunk_index": 0, "total_chunks": 1}
    kb._collection.upsert(ids=[f"{document_id}:0"], documents=["original"], metadatas=[old])
    assert [h["content"] for h in kb.search("policy")] == ["original"]
    kb.add_documents([{"title": "policy", "content": "new"}])
    preview = kb.get_document(document_id)
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise OSError("cleanup interrupted")
        m.setattr(kb, "_delete_chunks", fail)
        with pytest.raises(OSError):
            kb.delete_document(document_id, preview["version"])
    reopened = workers()
    assert reopened.doc_count == 0 and reopened.search("policy") == []
    with pytest.raises(DocumentMissing):
        reopened.get_document(document_id)
    assert reopened.delete_document(document_id, preview["version"]) == 1
    assert reopened._collection.count() == 0
    records = reopened._journal.collection.get(include=["documents", "metadatas"])
    assert all(text is None for text in records["documents"])
    assert all("title" not in m for m in records["metadatas"])


def test_large_shortening_deletes_old_rows_in_batches(workers, monkeypatch):
    kb = workers()
    monkeypatch.setattr(kb, "_mutation_batch_size", lambda: 3)
    original = kb._collection.delete
    batches = []
    def delete(*, ids):
        batches.append(len(ids))
        assert len(ids) <= 3
        original(ids=ids)
    monkeypatch.setattr(type(kb._collection), "delete", lambda self, *, ids: delete(ids=ids))
    kb.add_documents([{"title": "policy", "content": "x" * 5000}])
    assert kb.add_documents([{"title": "policy", "content": "short"}]) == 1
    assert batches == [3, 3, 3, 1] and kb._collection.count() == 1


def test_delayed_delete_cleanup_preserves_recreated_document(workers, monkeypatch):
    first, second = workers(), workers()
    first.add_documents([{"title": "policy", "content": "old"}])
    preview, = first.list_documents()["documents"]
    entered, resume = threading.Event(), threading.Event()
    cleanup = first._delete_chunks
    def delay(ids):
        entered.set()
        assert resume.wait(6)
        cleanup(ids)
    monkeypatch.setattr(first, "_delete_chunks", delay)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(first.delete_document, preview["document_id"], preview["version"])
        try:
            assert entered.wait(5)
            assert second.search("policy") == []
            second.add_documents([{"title": "policy", "content": "recreated"}])
        finally:
            resume.set()
        assert pending.result() == 1
    assert [h["content"] for h in second.search("policy")] == ["recreated"]
