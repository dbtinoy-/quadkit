"""Redis NX must not invent a successful atomic claim from an invalid reply."""

from unittest.mock import AsyncMock

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.stores.redis_state import RedisStateStore


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"), [(True, True), (False, False), (None, False)]
)
async def test_redis_nx_acknowledgements(reply, expected):
    client = type("Client", (), {"set": AsyncMock(return_value=reply)})()
    store = RedisStateStore(prefix="prefix:", client=client)
    assert await store.set_if_absent("key", {"value": 1}, 3) is expected
    client.set.assert_awaited_once_with("prefix:key", b'{"value":1}', ex=3, nx=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [1, 0, "OK", b"OK", [], {}, object()])
async def test_invalid_nx_response_is_unknown(reply):
    client = type("Client", (), {"set": AsyncMock(return_value=reply)})()
    with pytest.raises(RuntimeError, match="Invalid Redis atomic insert outcome"):
        await RedisStateStore(client=client).set_if_absent("key", "value", 3)
    assert client.set.await_count == 1  # write may already have happened


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, "5"])
async def test_invalid_ttl_never_reaches_redis(ttl):
    client = type("Client", (), {"set": AsyncMock()})()
    with pytest.raises(ValueError, match="positive integer"):
        await RedisStateStore(client=client).set_if_absent("key", "value", ttl)
    client.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, 0, 1, "yes", object()])
async def test_cache_wrapper_rejects_non_bool_custom_store_response(reply):
    class Store:
        set_if_absent = AsyncMock(return_value=reply)

    outcome = await RedisCacheBackend(Store()).set_if_absent("secret-key", "value", 3)
    assert outcome.is_err()
    assert "outcome unknown" in str(outcome.unwrap_err())
    assert "secret-key" not in str(outcome.unwrap_err())
