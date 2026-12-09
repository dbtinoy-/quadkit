"""Redis lock acknowledgements, validation, and diagnostic privacy."""

from unittest.mock import AsyncMock

import pytest

from quadkit.cache.stores.redis_lock import RedisLockStore


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [1, 0, "OK", b"OK", [], {}])
async def test_acquire_rejects_unknown_acknowledgements(bad):
    client = type("Client", (), {})()
    client.set = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await RedisLockStore(client=client).acquire("secret", owner="owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, False, None, "1", 2, -2])
@pytest.mark.parametrize("operation", ["release", "extend"])
async def test_mutations_reject_unknown_acknowledgements(bad, operation):
    client = type("Client", (), {})()
    client.eval = AsyncMock(return_value=bad)
    store = RedisLockStore(client=client)
    call = (
        store.release("secret", "token")
        if operation == "release"
        else store.extend("secret", "token", 30)
    )
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await call


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 0.1, float("nan"), 2**63])
async def test_invalid_ttl_never_reaches_redis(ttl):
    client = type("Client", (), {})()
    client.set, client.eval = AsyncMock(), AsyncMock()
    store = RedisLockStore(client=client)
    with pytest.raises(ValueError, match="positive integer"):
        await store.acquire("secret", ttl, owner="owner")
    with pytest.raises(ValueError, match="positive integer"):
        await store.extend("secret", "token", ttl)
    client.set.assert_not_awaited()
    client.eval.assert_not_awaited()


@pytest.mark.asyncio
async def test_context_rejects_malformed_release_ack():
    client = type("Client", (), {})()
    client.set = AsyncMock(return_value=True)
    client.eval = AsyncMock(return_value=True)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        async with RedisLockStore(client=client).locked("secret", owner="owner"):
            pass


@pytest.mark.asyncio
async def test_health_does_not_expose_url_or_exception():
    client = type("Client", (), {})()
    client.ping = AsyncMock(side_effect=ConnectionError("private exception"))
    health = await RedisLockStore(
        url="redis://user:private@host", client=client
    ).health_check()
    assert "private" not in repr(health)
    assert "redis://" not in repr(health)


@pytest.mark.asyncio
async def test_lock_logs_omit_resource_owner_token_and_exception(monkeypatch):
    from unittest.mock import Mock

    import quadkit.cache.stores.redis_lock as module

    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    client = type("Client", (), {})()
    client.set = AsyncMock(return_value=True)
    client.eval = AsyncMock(side_effect=ConnectionError("private-exception"))
    store = RedisLockStore(client=client)
    async with store.locked("private-resource", owner="private-owner") as token:
        pass
    calls = repr(logger.mock_calls)
    for secret in ("private-resource", "private-owner", "private-exception", token):
        assert secret not in calls
