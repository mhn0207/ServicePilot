import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from tooling.tool_manager import MCPToolManager, Tool, CircuitBreaker, CircuitState


def test_search_pipeline_and_cache_preserve_evidence_identity():
    from unittest.mock import AsyncMock
    async def run():
        manager = MCPToolManager(api_key='test')
        manager.rewrite_query = AsyncMock(return_value=['query'])
        item = {'title': '资料', 'content': '正文', 'document_id': 'doc', 'version': 'v',
                'chunk': 0, 'chunk_id': 'doc:v:0'}
        handler = AsyncMock(return_value=[item])
        manager.register(Tool('knowledge_search', '', handler, {}, cache_ttl=30))
        first = await manager.search_with_rewrite('knowledge_search', 'query', 3)
        cached = await manager.search_with_rewrite('knowledge_search', 'query', 3)
        assert first.success and cached.cached
        assert first.data == cached.data == [item]
        handler.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_queries", [{"退款条款"}, {"退款", "退款条款"}])
async def test_failed_recall_cannot_certify_an_empty_result(failed_queries):
    manager = MCPToolManager(api_key="test")
    manager.rewrite_query = AsyncMock(return_value=["退款", "退款条款"])

    async def retrieve(params, context):
        if params["query"] in failed_queries:
            raise RuntimeError("knowledge store unavailable")
        return []

    manager.register(Tool("knowledge_search", "", retrieve, {}, cache_ttl=30))
    try:
        for _ in range(2):
            result = await manager.search_with_rewrite("knowledge_search", "退款")
            assert not result.success and not result.cached and result.data == []
            assert "knowledge store unavailable" in result.error
    finally:
        await manager._client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent_conflict", [False, True])
async def test_rewritten_queries_cannot_combine_two_revisions_of_one_document(persistent_conflict):
    manager = MCPToolManager(api_key="test")
    manager.rewrite_query = AsyncMock(return_value=["退款", "退款条款"])
    old = {"document_id": "policy", "version": "v1", "chunk": 1, "content": "旧版尾条"}
    new = {"document_id": "policy", "version": "v2", "chunk": 0, "content": "新版条款"}
    original_reads = 0

    async def retrieve(params, context):
        nonlocal original_reads
        if params["query"] == "退款条款":
            return [new]
        original_reads += 1
        if original_reads == 1:
            return [old]
        return [old, new] if persistent_conflict else [new]

    manager.register(Tool("knowledge_search", "", retrieve, {}, cache_ttl=30))
    try:
        result = await manager.search_with_rewrite("knowledge_search", "退款", top_k=5)
        assert original_reads == 2
        if persistent_conflict:
            assert not result.success and result.data == []
        else:
            assert result.success and result.data == [new]
    finally:
        await manager._client.close()


@pytest.mark.asyncio
async def test_legacy_document_migration_during_rewritten_queries_discards_old_alias():
    manager = MCPToolManager(api_key="test")
    manager.rewrite_query = AsyncMock(return_value=["退款", "期限"])
    old = {"document_id": "", "content": "旧条款"}
    new = {"document_id": "policy", "version": "v2", "content": "新条款"}
    old_read = asyncio.Event()
    epoch = "before"

    async def generation():
        return epoch

    async def retrieve(params, context):
        nonlocal epoch
        if params["query"] == "期限":
            await old_read.wait()
            epoch = "published"
        if epoch == "before":
            old_read.set()
            return [old]
        return [new]

    manager.register(Tool("knowledge_search", "", retrieve, {}, cache_ttl=30, cache_epoch=generation))
    try:
        result = await manager.search_with_rewrite("knowledge_search", "退款")
        assert result.success and result.data == [new]
    finally:
        await manager._client.close()


def test_half_open_allows_one_probe_and_failure_reopens():
    breaker = CircuitBreaker(failure_threshold=2, recovery_s=0)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.allow()
    assert breaker.state == CircuitState.HALF_OPEN
    assert not breaker.allow()
    breaker.record_failure()
    assert breaker.state == CircuitState.OPEN
    assert breaker.allow()
    breaker.record_success()
    assert breaker.state == CircuitState.CLOSED


def test_cache_scope_invalidation_and_disabled_cache():
    async def run():
        manager = MCPToolManager(api_key='test')
        calls = []
        async def handler(params, context):
            calls.append(context['user_id'])
            return {'user': context['user_id'], 'call': len(calls)}
        manager.register(Tool('lookup', '', handler, {'required': ['id']}, cache_ttl=30))
        a = await manager.call('lookup', {'id': '1'}, {'user_id': 'a'})
        a.data['user'] = 'modified'
        cached = await manager.call('lookup', {'id': '1'}, {'user_id': 'a'})
        assert cached.cached and cached.data['user'] == 'a'
        b = await manager.call('lookup', {'id': '1'}, {'user_id': 'b'})
        assert not b.cached and b.data['user'] == 'b'
        manager.invalidate_cache('lookup')
        fresh = await manager.call('lookup', {'id': '1'}, {'user_id': 'a'})
        assert not fresh.cached
        await manager.call('lookup', {'id': '1'}, {'user_id': 'a'}, use_cache=False)
        again = await manager.call('lookup', {'id': '1'}, {'user_id': 'a'})
        assert again.data == fresh.data
    asyncio.run(run())


def test_in_flight_old_result_does_not_refill_invalidated_cache():
    async def run():
        manager = MCPToolManager(api_key='test')
        started, finish = asyncio.Event(), asyncio.Event()
        async def handler(params, context):
            started.set()
            await finish.wait()
            return ['old']
        manager.register(Tool('lookup', '', handler, {}, cache_ttl=30))
        task = asyncio.create_task(manager.call('lookup', {}))
        await started.wait()
        manager.invalidate_cache('lookup')
        finish.set()
        await task
        assert manager._get_cache('lookup', {}) is None
    asyncio.run(run())


def test_bad_parameters_do_not_trip_circuit():
    async def run():
        manager = MCPToolManager(api_key='test')
        async def handler(params, context):
            raise AssertionError('should not execute')
        tool = Tool('lookup', '', handler, {'required': ['id']})
        manager.register(tool)
        for _ in range(6):
            assert not (await manager.call('lookup', {})).success
        assert tool.breaker.state == CircuitState.CLOSED
    asyncio.run(run())


def test_rerank_repairs_missing_and_duplicate_indices_and_records_status():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    async def run():
        manager = MCPToolManager(api_key='test')
        manager._client.messages.create = AsyncMock(return_value=SimpleNamespace(
            content=[{'type':'text','text':'```json\n[2,2]\n```'}], stop_reason='end_turn'))
        data, changed = await manager._rerank_with_status('query', ['a','b','c','d'], 3)
        assert changed and data == ['c','a','b']
        manager._client.messages.create = AsyncMock(return_value=SimpleNamespace(
            content=[{'type':'text','text':'[9]'}], stop_reason='end_turn'))
        data, changed = await manager._rerank_with_status('query', ['a','b','c'], 2)
        assert not changed and data == ['a','b']
        data, changed = await manager._rerank_with_status('query', ['a'], 2)
        assert not changed and data == ['a']
    asyncio.run(run())


def test_failed_rerank_is_not_reported_as_success_or_cached_as_reranked():
    from unittest.mock import AsyncMock
    async def run():
        manager = MCPToolManager(api_key='test')
        async def handler(params, ctx):
            return ['a','b','c']
        manager.register(Tool('lookup', '', handler, {}, cache_ttl=30, supports_rerank=True))
        manager._client.messages.create = AsyncMock(side_effect=RuntimeError('model unavailable'))
        result = await manager.call('lookup', {}, rerank_top_k=2)
        assert result.success and not result.reranked and result.data == ['a','b']
        cached = await manager.call('lookup', {}, rerank_top_k=2)
        assert cached.cached and not cached.reranked
    asyncio.run(run())
