"""Live Redis NX acknowledgements and uncertain write outcomes."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.stores.redis_state import RedisStateStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("decode_responses", [True, False])
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
)
async def test_live_nx_claim_and_uncertain_response(decode_responses):
    import redis.asyncio as redis

    client = redis.from_url(
        os.environ["QUADKIT_TEST_REDIS_URL"], decode_responses=decode_responses
    )
    key = f"qk-nx-{uuid4().hex}"
    uncertain_key = key + "-uncertain"
    try:
        store = RedisStateStore(client=client)
        claims = await asyncio.gather(
            *(store.set_if_absent(key, {"owner": i}, 30) for i in range(30))
        )
        assert claims.count(True) == 1
        assert claims.count(False) == 29
        assert 0 < await client.ttl(key) <= 30
        assert (await store.get(key))["owner"] in range(30)

        class LostReply:
            async def set(self, *args, **kwargs):
                await client.set(*args, **kwargs)
                return "unexpected-private-response"

        cache = RedisCacheBackend(RedisStateStore(client=LostReply()))
        response = await cache.set_if_absent(uncertain_key, "claimed", 30)
        assert response.is_err()
        assert "unexpected-private-response" not in str(response.unwrap_err())
        assert await store.get(uncertain_key) == "claimed"
    finally:
        await client.delete(key, uncertain_key)
        await client.aclose()
