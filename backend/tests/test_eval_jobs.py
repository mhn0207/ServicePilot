import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import fakeredis.aioredis
from fakeredis import FakeServer
import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from api import main
from evaluation.jobs import EvaluationJobs, SharedEvaluation, SubmissionConflict


def test_jobs_return_immediately_and_run_serially_with_progress():
    async def run():
        jobs = EvaluationJobs(capacity=2)
        started, release = asyncio.Event(), asyncio.Event()
        async def runner(progress):
            progress(1, 2)
            started.set()
            await release.wait()
            progress(2, 2)
            return {'status': 'partial', 'total': 2}
        first = jobs.submit(runner)
        second = jobs.submit(runner)
        assert first['status'] == second['status'] == 'queued'
        with pytest.raises(RuntimeError):
            jobs.submit(runner)
        await started.wait()
        assert jobs.get(first['job_id'])['completed'] == 1
        assert jobs.get(second['job_id'])['status'] == 'queued'
        release.set()
        await asyncio.gather(*jobs.tasks)
        assert jobs.get(first['job_id'])['result']['status'] == 'partial'
        assert jobs.get(second['job_id'])['status'] == 'completed'
        assert jobs.get('missing') is None
        await jobs.close()
    asyncio.run(run())


def test_timeout_error_and_shutdown_are_terminal():
    async def run():
        jobs = EvaluationJobs(timeout=.01)
        async def slow(progress):
            await asyncio.sleep(10)
        job = jobs.submit(slow)
        await asyncio.gather(*jobs.tasks)
        assert jobs.get(job['job_id'])['status'] == 'failed'
        job = jobs.submit(slow)
        await asyncio.sleep(0)
        await jobs.close()
        assert jobs.get(job['job_id'])['status'] == 'cancelled'
        async def fail(progress):
            raise ValueError('private provider detail')
        job = jobs.submit(fail)
        await asyncio.gather(*jobs.tasks)
        assert 'private' not in jobs.get(job['job_id'])['error']
    asyncio.run(run())


@pytest.mark.asyncio
async def test_lost_eval_ack_replays_one_job_and_binds_authenticated_account_and_body(monkeypatch):
    token_a, token_b = 'a' * 24, 'b' * 24
    accounts = {token: {'user_id': owner, 'role': 'admin'}
                for token, owner in [(token_a, 'admin-a'), (token_b, 'admin-b')]}
    monkeypatch.setenv('SERVICEPILOT_API_TOKENS', json.dumps(accounts))
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    jobs = EvaluationJobs(capacity=1)
    release = asyncio.Event()
    runs = []

    async def execute(snapshot, progress):
        runs.append(snapshot)
        await release.wait()
        return {'total': 1}

    monkeypatch.setattr(main, '_eval_jobs', jobs)
    monkeypatch.setattr(main, '_evaluator', object())
    monkeypatch.setattr(main, '_execute_eval', execute)
    monkeypatch.setattr(main, '_memory', SimpleNamespace(_redis=redis))
    headers = {'Authorization': f'Bearer {token_a}', 'Idempotency-Key': str(uuid4())}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
        # The second caller has no job ID: it only has its original operation ID.
        first, retry = await asyncio.gather(client.post('/eval/run', headers=headers),
                                            client.post('/eval/run', headers=headers, json={}))
        assert first.status_code == retry.status_code == 202
        job_id = first.json()['job_id']
        assert retry.json()['job_id'] == job_id
        assert (await client.post('/eval/run', headers=headers, json={'intent_cases': []})).status_code == 409
        other_headers = {**headers, 'Authorization': f'Bearer {token_b}'}
        assert (await client.post('/eval/run', headers=other_headers)).status_code == 429
        release.set()
        await asyncio.gather(*jobs.tasks)
        assert len(runs) == 1
        assert (await client.get('/eval/jobs/' + job_id, headers=headers)).json()['result'] == {'total': 1}
        completed = await client.post('/eval/run', headers=headers)
        assert completed.json()['status'] == 'completed'
        other = await client.post('/eval/run', headers=other_headers)
        assert other.status_code == 202 and other.json()['job_id'] != job_id
        await asyncio.gather(*jobs.tasks)
        assert len(runs) == 2
        jobs.jobs.pop(job_id)
        assert (await client.get('/eval/jobs/' + job_id, headers=headers)).json() == completed.json()
        # A new process reads the same terminal snapshot, even if local retention evicted it.
        monkeypatch.setattr(main, '_eval_jobs', EvaluationJobs())
        assert (await client.post('/eval/run', headers=headers)).json() == completed.json()
        assert (await client.get('/eval/jobs/' + job_id, headers=headers)).json() == completed.json()
    assert len(runs) == 2
    await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('different_worker', [False, True])
async def test_lost_redis_registration_reply_leaves_job_safe_to_accept_on_retry(monkeypatch, different_worker):
    token = 'a' * 24
    monkeypatch.setenv('SERVICEPILOT_API_TOKENS', json.dumps({token: {'user_id': 'admin', 'role': 'admin'}}))
    headers = {'Authorization': f'Bearer {token}', 'Idempotency-Key': str(uuid4())}
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        jobs = EvaluationJobs()
        execute = AsyncMock(return_value={'total': 1})
        monkeypatch.setattr(main, '_eval_jobs', jobs)
        monkeypatch.setattr(main, '_evaluator', object())
        monkeypatch.setattr(main, '_execute_eval', execute)
        monkeypatch.setattr(main, '_memory', SimpleNamespace(_redis=redis))
        set_receipt = redis.set

        async def save_then_disconnect(*args, **kwargs):
            await set_receipt(*args, **kwargs)
            raise RedisConnectionError('test: Redis committed registration, then lost the reply')

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            with monkeypatch.context() as first:
                first.setattr(redis, 'set', save_then_disconnect)
                assert (await client.post('/eval/run', headers=headers)).status_code == 503
            execute.assert_not_awaited()
            if different_worker:
                jobs = EvaluationJobs()
                monkeypatch.setattr(main, '_eval_jobs', jobs)
            retry = await client.post('/eval/run', headers=headers)
            assert retry.status_code == 202
            job_id = retry.json()['job_id']
            await asyncio.gather(*jobs.tasks)
            assert (await client.get(f'/eval/jobs/{job_id}', headers=headers)).json()['result'] == {'total': 1}
            assert (await client.post('/eval/run', headers=headers)).json()['job_id'] == job_id
            execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('claim_committed', [False, True])
async def test_lost_execution_claim_reply_is_checked_before_running_paid_work(monkeypatch, claim_committed):
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        jobs = EvaluationJobs()
        runner = AsyncMock(return_value={'ok': True})
        original = redis.eval
        claim_attempts = 0

        async def interrupt_once(*args):
            nonlocal claim_attempts
            if not args[4].startswith('pending:'):
                return await original(*args)
            claim_attempts += 1
            if claim_attempts == 1:
                if claim_committed:
                    await original(*args)
                raise RedisConnectionError('test: no execution-claim acknowledgement')
            return await original(*args)

        monkeypatch.setattr(redis, 'eval', interrupt_once)
        args = dict(redis=redis, owner='reviewer', operation=uuid4(), payload={})
        job = await jobs.admit(runner, **args)
        await asyncio.gather(*jobs.tasks)
        assert claim_attempts == (1 if claim_committed else 2)
        assert (await jobs.admit(runner, **args))['status'] == 'completed'
        assert jobs.get(job['job_id'])['result'] == {'ok': True}
        runner.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('claim_committed', [False, True])
async def test_lost_claim_and_confirmation_recover_once_across_workers(monkeypatch, claim_committed):
    server = FakeServer()
    async with (
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as redis,
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as other_redis,
    ):
        first, other = EvaluationJobs(), EvaluationJobs()
        runner = AsyncMock(return_value={'ok': True})
        confirmation_lost = asyncio.Event()
        original_eval, original_get = redis.eval, redis.get
        lose_confirmation = False

        async def interrupt_eval(*args):
            nonlocal lose_confirmation
            if confirmation_lost.is_set():
                return await original_eval(*args)
            if claim_committed:
                await original_eval(*args)
            lose_confirmation = True
            raise RedisConnectionError('execution claim acknowledgement lost')

        async def interrupt_get(*args):
            if lose_confirmation and not confirmation_lost.is_set():
                confirmation_lost.set()
                raise RedisConnectionError('execution claim confirmation lost')
            return await original_get(*args)

        monkeypatch.setattr(redis, 'eval', interrupt_eval)
        monkeypatch.setattr(redis, 'get', interrupt_get)
        opts = dict(operation=uuid4(), owner='reviewer', payload={})
        original = await first.admit(runner, redis=redis, **opts)
        job_id = original['job_id']
        await asyncio.wait_for(confirmation_lost.wait(), 5)
        assert first.get(job_id)['status'] == 'queued'
        runner.assert_not_awaited()

        if not claim_committed:
            token = 'a' * 24
            monkeypatch.setenv('SERVICEPILOT_API_TOKENS', json.dumps({token: {'user_id': 'reviewer', 'role': 'admin'}}))
            monkeypatch.setattr(main, '_eval_jobs', other)
            monkeypatch.setattr(main, '_memory', SimpleNamespace(_redis=other_redis))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
                waiting = await client.get(f'/eval/jobs/{job_id}', headers={'Authorization': f'Bearer {token}'})
            assert waiting.status_code == 503
            assert waiting.json()['code'] == 'eval_submission_pending'
            assert '原操作编号' in waiting.json()['detail']

        retries = await asyncio.gather(
            other.admit(runner, redis=other_redis, **opts),
            first.admit(runner, redis=redis, **opts),
        )
        assert {job['job_id'] for job in retries} == {job_id}
        await asyncio.wait_for(asyncio.gather(*first.tasks, *other.tasks), 5)
        runner.assert_awaited_once()
        completed = [state for worker in (first, other) if (state := worker.get(job_id))]
        assert [state['result'] for state in completed] == [{'ok': True}]


@pytest.mark.asyncio
async def test_workers_race_for_one_evaluation_and_store_failure_never_starts_runner():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    workers = [EvaluationJobs(), EvaluationJobs()]
    runner = AsyncMock(return_value={'ok': True})
    args = dict(redis=redis, owner='reviewer', operation=uuid4(), payload={'intent_cases': []})
    first, second = await asyncio.gather(*(worker.admit(runner, **args) for worker in workers))
    assert first['job_id'] == second['job_id']
    await asyncio.gather(*(task for worker in workers for task in worker.tasks))
    runner.assert_awaited_once()
    with pytest.raises(SubmissionConflict):
        await workers[1].admit(runner, **{**args, 'payload': {}})
    with pytest.raises(RedisConnectionError):
        await workers[0].admit(runner, **{**args, 'redis': AsyncMock(get=AsyncMock(side_effect=RedisConnectionError))})
    runner.assert_awaited_once()
    await redis.aclose()


@pytest.mark.asyncio
async def test_shared_job_progress_interrupted_owner_and_eventual_result(monkeypatch):
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        first, replacement = EvaluationJobs(), EvaluationJobs()
        started, release = asyncio.Event(), asyncio.Event()
        progress_saved = asyncio.Event()
        calls = []

        async def interrupted_heartbeat(state, job):
            # Publish a progress sample, then simulate the loss of this worker's
            # connection until its runner finishes. No timer races the reader.
            await started.wait()
            await state.write(state.claim, state.claim, job)
            progress_saved.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(SharedEvaluation, 'heartbeat', interrupted_heartbeat)

        async def runner(progress):
            calls.append(1)
            progress(1, 3)
            started.set()
            await release.wait()
            return {'total': 3}

        opts = dict(redis=redis, operation=uuid4(), owner='admin', payload={})
        job = await first.admit(runner, **opts)
        job_id = job['job_id']
        await asyncio.wait_for(progress_saved.wait(), 5)
        try:
            assert (await replacement.lookup(redis, job_id))['completed'] == 1
            # Model the state after its short TTL elapsed. FakeRedis may keep a
            # zero-TTL key visible until its simulated millisecond advances.
            assert await redis.delete(first.receipt_key(job_id) + ':job') == 1
            assert (await replacement.lookup(redis, job_id))['status'] == 'outcome_unknown'
            assert (await replacement.admit(runner, **opts))['job_id'] == job_id
            assert len(calls) == 1
        finally:
            release.set()
            await asyncio.gather(*first.tasks, *replacement.tasks)
        result = await replacement.lookup(redis, job_id)
        assert result['status'] == 'completed' and result['result'] == {'total': 3}


@pytest.mark.asyncio
@pytest.mark.parametrize('after_commit', [False, True])
async def test_terminal_write_disconnect_retries_without_rerunning(monkeypatch, after_commit):
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        first, replacement = EvaluationJobs(), EvaluationJobs()
        attempts = 0
        original = redis.eval
        async def lose_terminal_ack(*args):
            nonlocal attempts
            if args[5].startswith('finished:'):
                attempts += 1
                if attempts == 1:
                    if after_commit:
                        await original(*args)
                    raise RedisConnectionError('lost terminal write acknowledgement')
            return await original(*args)

        monkeypatch.setattr(redis, 'eval', lose_terminal_ack)
        runner = AsyncMock(return_value={'ok': True})
        opts = dict(redis=redis, operation=uuid4(), owner='admin', payload={})
        await first.admit(runner, **opts)
        await asyncio.gather(*first.tasks)
        assert (await replacement.admit(runner, **opts))['result'] == {'ok': True}
        assert attempts == 2
        runner.assert_awaited_once()
