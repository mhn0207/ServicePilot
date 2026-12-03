"""进程内有界评测任务队列；单 worker 串行执行，避免基线并发覆盖。"""
import asyncio
import copy
import hashlib
import json
import logging
import time
import uuid
from redis.exceptions import RedisError


class SubmissionConflict(ValueError):
    """The caller reused an operation ID for different evaluation inputs."""


class _ClaimUnavailable(RuntimeError):
    """There is no execution claim for this worker."""


class SharedEvaluation:
    """Keep the execution claim and its public job snapshot consistent in Redis."""

    heartbeat_seconds = 10
    # Compare the entire claim, including its execution ID. Late writes cannot
    # revive a terminal job or overwrite a later use of an expired operation ID.
    write_script = """
        if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
        local ttl = redis.call('pttl', KEYS[1])
        if ttl <= 0 then return 0 end
        if tonumber(ARGV[5]) > 0 then ttl = tonumber(ARGV[5]) end
        redis.call('set', KEYS[1], ARGV[2], 'PX', ttl)
        local limit = tonumber(ARGV[4])
        if limit > 0 then ttl = math.min(ttl, limit) end
        redis.call('set', KEYS[2], ARGV[3], 'PX', ttl)
        return 1
    """

    def __init__(self, redis, key, fingerprint, retention_seconds):
        self.redis = redis
        self.key = key
        self.pending = f'pending:{fingerprint}'
        self.claim = f'{uuid.uuid4().hex}:{fingerprint}'
        self.finished = f'finished:{fingerprint}'
        self.retention_seconds = retention_seconds

    async def write(self, expected, new, job, *, terminal=False):
        lifetime = 0 if terminal else int(3 * self.heartbeat_seconds * 1000)
        # A delayed confirmation can happen near the end of registration's
        # lifetime. Cover the whole paid run from the instant the claim wins.
        renew_ms = self.retention_seconds * 1000 if expected == self.pending else 0
        async with asyncio.timeout(5):
            return await self.redis.eval(
                self.write_script, 2, self.key, self.key + ':job',
                expected, new, json.dumps(job, ensure_ascii=False), lifetime, renew_ms,
            )

    async def confirm(self, job):
        # Install the live snapshot in the same transaction as the claim. A lost
        # acknowledgement is resolved before the first model call.
        running = {**job, 'status': 'running'}
        try:
            if await self.write(self.pending, self.claim, running):
                return True
        except (RedisError, TimeoutError):
            pass
        try:
            async with asyncio.timeout(5):
                current = await self.redis.get(self.key)
        except (RedisError, TimeoutError):
            return False
        if current == self.pending:
            return False
        if current != self.claim:
            raise _ClaimUnavailable
        return True

    async def heartbeat(self, job):
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            try:
                if not await self.write(self.claim, self.claim, job):
                    return
            except (RedisError, TimeoutError):
                continue

    async def finish(self, job):
        # Retrying this write never invokes the runner. If Redis committed a
        # write but lost its reply, the terminal claim rejects the duplicate.
        await self.write(self.claim, self.finished, job, terminal=True)


class EvaluationJobs:
    pending_owner = "pending"
    receipt_ttl = 86400

    def __init__(self, capacity=8, retained=50, timeout=1800):
        self.capacity, self.retained, self.timeout = capacity, retained, timeout
        self.jobs = {}
        self.tasks = set()
        self.publishing = set()
        self.lock = asyncio.Lock()
        self.admission = asyncio.Lock()
        self.closing = False

    def _check_capacity(self):
        if sum(j['status'] in ('queued', 'running') for j in self.jobs.values()) >= self.capacity:
            raise RuntimeError('评测队列已满，请稍后再试')

    async def admit(self, runner, *, run_id=None, redis=None, operation=None, owner=None, payload=None):
        """Reserve a paid submission before scheduling its runner, even if HTTP delivery fails."""
        async with self.admission:
            if operation is None:
                return self.submit(runner, run_id=run_id)

            scope = json.dumps([owner, str(operation)]).encode()
            job_id = hashlib.sha256(scope).hexdigest()
            receipt_key = self.receipt_key(job_id)
            encoded = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
            fingerprint = hashlib.sha256(encoded).hexdigest()
            pending = f'{self.pending_owner}:{fingerprint}'
            previous = await redis.get(receipt_key)
            if previous is None:
                self._check_capacity()
                previous = await redis.set(receipt_key, pending, nx=True, get=True, ex=self.receipt_ttl) or pending
            if previous.partition(':')[2] != fingerprint:
                raise SubmissionConflict('同一 Idempotency-Key 不能用于不同的评测内容')
            if previous != pending:
                return await self.lookup(redis, job_id) or {'job_id': job_id, 'status': 'accepted'}
            existing = self.get(job_id)
            if existing and existing['status'] in {'queued', 'running'}:
                return existing

            shared = SharedEvaluation(redis, receipt_key, fingerprint, self.receipt_ttl)
            return self.submit(runner, job_id=job_id, shared=shared)

    async def lookup(self, redis, job_id):
        key = self.receipt_key(job_id)
        receipt, snapshot = await redis.mget(key, key + ':job')
        if receipt is None:
            return None
        if snapshot is not None:
            return json.loads(snapshot)
        if receipt.startswith('pending:'):
            local = self.get(job_id)
            if local and local['status'] == 'queued':
                return local
            return {'job_id': job_id, 'status': 'pending'}
        # Older workers did not publish snapshots. The same rule applies if a
        # current worker stopped sending heartbeats before saving its result.
        return {'job_id': job_id, 'status': 'outcome_unknown',
                'error': f'任务 {job_id} 已取得执行权，暂时无法确认执行结果，可能已计费。请先核对原任务。'}

    @staticmethod
    def receipt_key(job_id):
        return f'servicepilot:eval:submission:v1:{job_id}'

    def submit(self, runner, *, run_id=None, job_id=None, shared=None):
        self._check_capacity()
        for key in list(self.jobs):
            if len(self.jobs) < self.retained:
                break
            if self.jobs[key]['status'] not in ('queued', 'running'):
                del self.jobs[key]
        job = dict(job_id=job_id or uuid.uuid4().hex, status='queued', completed=0, total=0,
                   created_at=time.time(), result=None, error=None)
        if run_id is not None:
            job['run_id'] = run_id
        self.jobs[job['job_id']] = job
        task = asyncio.create_task(self._execute(job, runner, shared))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return self.get(job['job_id'])

    def get(self, job_id):
        return copy.deepcopy(self.jobs.get(job_id))

    async def _execute(self, job, runner, shared):
        claim_deadline = time.monotonic() + self.receipt_ttl
        retry_delay = .25
        heartbeat = None
        try:
            def progress(completed, total):
                job.update(completed=completed, total=total)

            while True:
                async with self.lock:
                    if shared is None or await shared.confirm(job):
                        job['status'] = 'running'
                        if shared is not None:
                            heartbeat = asyncio.create_task(shared.heartbeat(job))
                        job['result'] = await asyncio.wait_for(runner(progress), self.timeout)
                        job['status'] = 'completed'
                        return
                # Confirmation can fail after Redis committed. Keep this queued
                # job available for its owner to confirm again without running.
                remaining = claim_deadline - time.monotonic()
                if remaining <= 0:
                    raise _ClaimUnavailable
                await asyncio.sleep(min(retry_delay, remaining))
                retry_delay = min(2 * retry_delay, 5)
        except asyncio.CancelledError:
            job.update(status='cancelled', error='服务关闭，评测任务已取消')
            raise
        except _ClaimUnavailable:
            self.jobs.pop(job['job_id'], None)
        except asyncio.TimeoutError:
            job.update(status='failed', error='评测超过任务时间上限')
        except Exception as ex:
            job.update(status='failed', error=f'评测执行失败：{type(ex).__name__}')
        finally:
            job['finished_at'] = time.time()
            if heartbeat is not None:
                task = asyncio.current_task()
                self.publishing.add(task)
                heartbeat.cancel()
                try:
                    await asyncio.gather(heartbeat, return_exceptions=True)
                    while True:
                        try:
                            await shared.finish(job)
                            break
                        except (RedisError, TimeoutError):
                            if self.closing or time.monotonic() >= claim_deadline:
                                logging.getLogger(__name__).warning('无法保存评测终态 job=%s', job['job_id'])
                                break
                            await asyncio.sleep(retry_delay)
                            retry_delay = min(2 * retry_delay, 5)
                finally:
                    self.publishing.discard(task)

    async def close(self):
        self.closing = True
        tasks = list(self.tasks)
        for task in tasks:
            if task not in self.publishing:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.closing = False
