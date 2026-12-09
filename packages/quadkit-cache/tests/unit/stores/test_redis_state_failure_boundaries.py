"""Redis state-store response validation and diagnostic privacy."""

from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.contracts.core import HealthStatus


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, False, 1, "OK", b"OK", [], object()])
async def test_plain_set_requires_redis_py_true_ack(reply):
    client = Mock(set=AsyncMock(return_value=reply))
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await RedisStateStore(client=client).set("key", "value")
    client.set.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, "1"])
async def test_invalid_ttl_is_rejected_before_client_io(ttl):
    client = Mock(set=AsyncMock(), expire=AsyncMock())
    store = RedisStateStore(client=client)
    for call in (
        store.set("key", "value", ttl),
        store.set_many({}, ttl),
        store.expire("key", ttl),
    ):
        with pytest.raises(ValueError, match="TTL"):
            await call
    client.set.assert_not_awaited()
    client.expire.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [True, False, None, "1", 2, -1])
async def test_exists_requires_exact_integer_reply(reply):
    store = RedisStateStore(client=Mock(exists=AsyncMock(return_value=reply)))
    with pytest.raises(RuntimeError, match="exists"):
        await store.exists("key")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, "OK", 2, -1, [], object()])
async def test_expire_rejects_malformed_ack(reply):
    store = RedisStateStore(client=Mock(expire=AsyncMock(return_value=reply)))
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await store.expire("key", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, True, -3, 1.2, "42"])
async def test_ttl_rejects_malformed_ack(reply):
    store = RedisStateStore(client=Mock(ttl=AsyncMock(return_value=reply)))
    with pytest.raises(RuntimeError, match="TTL"):
        await store.ttl("key")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, [], [b"1"], [b"1", b"2", b"3"], "12"])
async def test_bulk_response_must_match_requested_count(reply):
    store = RedisStateStore(client=Mock(mget=AsyncMock(return_value=reply)))
    with pytest.raises(RuntimeError, match="bulk read"):
        await store.get_many(["a", "b"])


@pytest.mark.asyncio
async def test_empty_bulk_needs_no_io_and_empty_value_is_corruption():
    client = Mock(get=AsyncMock(return_value=b""), mget=AsyncMock())
    store = RedisStateStore(client=client)
    assert await store.get_many([]) == {}
    client.mget.assert_not_awaited()
    with pytest.raises(ValueError, match=r"Input|Expecting"):
        await store.get("a")


@pytest.mark.asyncio
async def test_health_does_not_disclose_url_or_exception_text():
    secret = "super-secret-token"
    client = Mock(ping=AsyncMock(side_effect=ConnectionError(secret)))
    result = await RedisStateStore(
        url=f"redis://user:{secret}@localhost", client=client
    ).health_check()
    assert result.status == HealthStatus.UNHEALTHY
    assert secret not in repr(result)
    assert "url" not in result.details


@pytest.mark.asyncio
async def test_false_ping_is_not_healthy():
    client = Mock(ping=AsyncMock(return_value=False))
    result = await RedisStateStore(client=client).health_check()
    assert result.status == HealthStatus.UNHEALTHY
