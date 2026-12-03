"""Share the knowledge cache generation across API workers."""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

from redis.exceptions import RedisError

from core.concurrency import LeaseLostError, redis_lease


class PublicationUnconfirmed(RuntimeError):
    def __init__(self, sequence=None):
        super().__init__("未能核实知识库发布结果")
        self.sequence = sequence


class KnowledgeRevision:
    key = "servicepilot:knowledge:revision:v1"

    def __init__(self, redis, publication_token=None):
        self.redis = redis
        self.publication_token = publication_token

    async def current(self) -> str | None:
        try:
            async with asyncio.timeout(.5):
                value = await self.redis.get(self.key)
                if value is None:
                    await self.redis.set(self.key, uuid4().hex, nx=True)
                    value = await self.redis.get(self.key)
                if value and value.startswith("dirty:"):
                    return await self._recover(value)
        except (RedisError, TimeoutError):
            return None
        return value

    async def _recover(self, marker):
        parts = marker.split(":")
        if self.publication_token is None or len(parts) != 3 or not parts[2].isdecimal():
            return None
        sequence = int(parts[2])
        try:
            token = await asyncio.to_thread(self.publication_token, sequence)
        except Exception:
            return None
        if token is None:
            return None
        # A journal slot has a single immutable winner. A missing slot may
        # still be filled by the timed-out write, so leave caching disabled.
        confirmed = f"{sequence}:{token}"
        if await self._publish(marker, confirmed):
            return confirmed
        return None

    @asynccontextmanager
    async def mutation(self):
        async with redis_lease(self.redis, f"lock:{self.key}", wait_s=5):
            revision = uuid4().hex
            marker = f"dirty:{revision}"
            previous = await self.redis.set(self.key, marker, get=True)
            try:
                yield marker
            except LeaseLostError:
                # A stale writer can still be unwinding. Leave reads uncached
                # until a subsequent, successfully fenced write publishes its epoch.
                raise
            except PublicationUnconfirmed as ex:
                if ex.sequence is not None:
                    await self._publish(marker, f"{marker}:{ex.sequence}")
                elif previous and previous.startswith("dirty:"):
                    # BEGIN did not fence an earlier publication. Carry its
                    # unresolved slot forward without reviving the old marker.
                    if previous.count(":") == 2:
                        await self._publish(marker, f"{marker}:{previous.rsplit(':', 1)[1]}")
                else:
                    await self._publish(marker, revision)
                raise
            except Exception:
                # A multi-step Chroma write may have changed data before failing.
                await self._publish(marker, revision)
                raise
            else:
                await self._publish(marker, revision)

    async def check_writer(self, marker):
        if await self.redis.get(self.key) != marker:
            raise LeaseLostError("知识库写入已失效")

    async def _publish(self, marker, revision):
        return await self.redis.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('set', KEYS[1], ARGV[2]) end",
            1, self.key, marker, revision,
        )
