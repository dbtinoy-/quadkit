"""Real Redis behavior and committed writes with a lost acknowledgement."""

import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_state import RedisStateStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("decode_responses", [True, False])
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
)
async def test_redis_state_roundtrip_and_ambiguous_write(decode_responses):
    import redis.asyncio as redis

    client = redis.from_url(
        os.environ["QUADKIT_TEST_REDIS_URL"], decode_responses=decode_responses
    )
    prefix = "qk-state-" + uuid4().hex + ":"
    store = RedisStateStore(client=client, prefix=prefix)
    try:
        await store.set("a", {"n": 1}, 30)
        assert await store.get("a") == {"n": 1}
        assert await store.exists("a")
        assert await store.get_many(["a", "missing"]) == {"a": {"n": 1}}
        assert await store.expire("a", 15)
        assert 0 <= await store.ttl("a") <= 15
        assert not await store.expire("missing", 1)
        assert await store.delete("a")

        class LostReply:
            async def set(self, *args, **kwargs):
                await client.set(*args, **kwargs)

        with pytest.raises(RuntimeError, match="outcome unknown"):
            await RedisStateStore(client=LostReply(), prefix=prefix).set(
                "a", "committed"
            )
        assert await store.get("a") == "committed"
    finally:
        await client.delete(prefix + "a", prefix + "missing")
        await client.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
)
async def test_set_many_failure_can_leave_earlier_committed_values():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    prefix = "qk-state-" + uuid4().hex + ":"

    class FailSecond:
        async def set(self, key, value, ex=None):
            if key.endswith(":second"):
                raise ConnectionError("lost connection")
            return await client.set(key, value, ex=ex)

    try:
        with pytest.raises(ConnectionError, match="lost connection"):
            await RedisStateStore(client=FailSecond(), prefix=prefix).set_many(
                {"first": 1, "second": 2}
            )
        store = RedisStateStore(client=client, prefix=prefix)
        assert await store.get("first") == 1
        assert await store.get("second") is None
    finally:
        await client.delete(prefix + "first", prefix + "second")
        await client.aclose()
