"""Service-backed Redis lock ownership and uncertain acknowledgement checks."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_lock import RedisLockStore
from quadkit.contracts.exceptions.components import LockOwnershipError


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("decode_responses", [True, False])
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
)
async def test_lock_ownership_and_lost_response(decode_responses):
    import redis.asyncio as redis

    client = redis.from_url(
        os.environ["QUADKIT_TEST_REDIS_URL"], decode_responses=decode_responses
    )
    resource = "qk-lock-" + uuid4().hex
    store = RedisLockStore(client=client)
    try:
        results = await asyncio.gather(
            *(store.acquire(resource, ttl=30, owner=f"worker-{i}") for i in range(25))
        )
        winners = [item for item in results if item is not None]
        assert len(winners) == 1
        token = winners[0]
        assert await store.is_locked(resource)
        with pytest.raises(LockOwnershipError):
            await store.release(resource, "not-the-owner")
        await store.extend(resource, token, 60)
        assert 0 < await client.ttl("lock:" + resource) <= 60
        await store.release(resource, token)
        assert not await store.is_locked(resource)

        class LostReply:
            async def set(self, *args, **kwargs):
                await client.set(*args, **kwargs)
                return "unexpected-secret"

        with pytest.raises(RuntimeError, match="outcome unknown") as caught:
            await RedisLockStore(client=LostReply()).acquire(resource, owner="worker")
        assert "unexpected-secret" not in str(caught.value)
        assert await store.is_locked(resource)
    finally:
        await client.delete("lock:" + resource)
        await client.aclose()
