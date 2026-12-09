"""Conditional Redis mutation and capability forwarding (simulated client)."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.backends.redis.resilient import ResilientRedisCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.cache.stores.redis_state import (
    _COMPARE_AND_DELETE,
    _COMPARE_AND_SET,
    RedisStateStore,
)
from quadkit.contracts.infra.cache import CompareAndSwapCacheBackendProtocol
from quadkit.contracts.infra.state import CompareAndSwapStateStoreProtocol
from quadkit.result import Ok


class FakeRedis:
    """Models the intended EVAL semantics; does not interpret the Lua script."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[Any, int | None]] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def eval(self, script: str, keys: int, *args: Any) -> int:
        self.calls.append((script, keys, *args))
        assert keys == 1
        key, expected = args[:2]
        entry = self.entries.get(key)
        if entry is None or entry[0] != expected:
            return 0
        if script == _COMPARE_AND_DELETE:
            del self.entries[key]
            return 1
        assert script == _COMPARE_AND_SET
        _, _, value, ttl = args
        self.entries[key] = value, int(ttl) if ttl else None
        return 1


class Breaker:
    async def call(self, fn: Any, *args: Any) -> Any:
        return await fn(*args)


@pytest.mark.asyncio
async def test_atomic_mutation_round_trip_prefixes_and_ttl() -> None:
    client = FakeRedis()
    state = RedisStateStore(prefix="state:", client=client)
    backend = RedisCacheBackend(
        state, CacheOperationConfig(key_prefix="cache", default_ttl=45)
    )
    wrapped = ResilientRedisCacheBackend(backend, Breaker())
    assert isinstance(state, CompareAndSwapStateStoreProtocol)
    assert isinstance(backend, CompareAndSwapCacheBackendProtocol)
    assert isinstance(wrapped, CompareAndSwapCacheBackendProtocol)
    assert backend.supports_conditional_mutations is True
    assert wrapped.supports_conditional_mutations is True
    key = "state:cache:request"
    client.entries[key] = state._serialize_value("owner-A"), 60

    assert (
        await wrapped.compare_and_set("request", "wrong", {"result": 1}, 20)
    ).unwrap() is False
    assert client.entries[key][1] == 60
    assert (
        await wrapped.compare_and_set("request", "owner-A", {"result": 1}, 20)
    ).unwrap() is True
    assert client.entries[key] == (state._serialize_value({"result": 1}), 20)
    assert (await wrapped.compare_and_delete("request", "owner-A")).unwrap() is False
    client.entries[key] = state._serialize_value("owner-B"), 60
    assert (
        await wrapped.compare_and_set("request", "owner-A", "stale", 10)
    ).unwrap() is False
    assert (
        await wrapped.compare_and_set("request", "owner-B", "done", None)
    ).unwrap() is True
    assert client.entries[key] == (state._serialize_value("done"), None)
    assert (await wrapped.compare_and_delete("request", "done")).unwrap() is True
    assert (await wrapped.compare_and_delete("request", "done")).unwrap() is False
    assert all(call[1:3] == (1, key) for call in client.calls)


@pytest.mark.asyncio
async def test_single_winner_for_simultaneous_conditional_replacements() -> None:
    client = FakeRedis()
    state = RedisStateStore(client=client)
    client.entries["key"] = state._serialize_value("owner"), 60
    results = await asyncio.gather(
        *(state.compare_and_set("key", "owner", f"value-{i}", 60) for i in range(50))
    )
    assert results.count(True) == 1
    assert results.count(False) == 49


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.5])
async def test_invalid_ttl_rejected_before_driver(ttl: Any) -> None:
    client = Mock()
    state = RedisStateStore(client=client)
    with pytest.raises(ValueError, match="positive integer"):
        await state.compare_and_set("key", "owner", "value", ttl)
    result = await RedisCacheBackend(state).compare_and_set(
        "key", "owner", "value", ttl
    )
    assert result.is_err()
    client.eval.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_expected_rejected_before_driver() -> None:
    client = Mock()
    state = RedisStateStore(client=client)
    with pytest.raises(TypeError, match="string"):
        await state.compare_and_set("key", 1, "value")
    with pytest.raises(TypeError, match="string"):
        await state.compare_and_delete("key", None)
    client.eval.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, True, -1, 2, "1"])
async def test_invalid_driver_result_is_not_reported_as_success_or_mismatch(
    response: Any,
) -> None:
    client = Mock()
    client.eval = AsyncMock(return_value=response)
    state = RedisStateStore(client=client)
    with pytest.raises(RuntimeError, match="Invalid Redis"):
        await state.compare_and_set("key", "owner", "value")
    backend = RedisCacheBackend(state)
    assert (await backend.compare_and_set("key", "owner", "value")).is_err()
    assert (await backend.compare_and_delete("key", "owner")).is_err()


@pytest.mark.asyncio
async def test_missing_capability_or_bad_outcome_fails_closed() -> None:
    unsupported = RedisCacheBackend(cast("Any", object()))
    assert unsupported.supports_conditional_mutations is False
    assert (
        ResilientRedisCacheBackend(
            unsupported, Breaker()
        ).supports_conditional_mutations
        is False
    )
    assert (await unsupported.compare_and_set("key", "owner", "value")).is_err()
    assert (await unsupported.compare_and_delete("key", "owner")).is_err()
    wrapped = ResilientRedisCacheBackend(cast("Any", object()), Breaker())
    assert (await wrapped.compare_and_set("key", "owner", "value")).is_err()
    assert (await wrapped.compare_and_delete("key", "owner")).is_err()

    class BadState:
        compare_and_set = AsyncMock(return_value=1)
        compare_and_delete = AsyncMock(return_value=None)

    backend = RedisCacheBackend(cast("Any", BadState()))
    assert (await backend.compare_and_set("key", "owner", "value")).is_err()
    assert (await backend.compare_and_delete("key", "owner")).is_err()

    class BadCache:
        supports_conditional_mutations = True
        compare_and_set = AsyncMock(return_value=Ok(1))
        compare_and_delete = AsyncMock(return_value=None)

    wrapped = ResilientRedisCacheBackend(cast("Any", BadCache()), Breaker())
    assert (await wrapped.compare_and_set("key", "owner", "value")).is_err()
    assert (await wrapped.compare_and_delete("key", "owner")).is_err()


@pytest.mark.asyncio
async def test_failure_redacts_key_token_value_and_backend_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quadkit.cache.backends.redis.backend as backend_module
    import quadkit.cache.backends.redis.resilient as resilient_module

    logger = Mock()
    monkeypatch.setattr(backend_module, "logger", logger)
    monkeypatch.setattr(resilient_module, "logger", logger)
    client = Mock()
    client.eval = AsyncMock(side_effect=RuntimeError("secret-backend-error"))
    backend = ResilientRedisCacheBackend(
        RedisCacheBackend(RedisStateStore(client=client)), Breaker()
    )
    for result in (
        await backend.compare_and_set("secret-key", "secret-token", "secret-value", 60),
        await backend.compare_and_delete("secret-key", "secret-token"),
    ):
        assert result.is_err()
        combined = str(result.unwrap_err()) + repr(logger.mock_calls)
        assert all(
            secret not in combined
            for secret in (
                "secret-key",
                "secret-token",
                "secret-value",
                "secret-backend-error",
            )
        )


@pytest.mark.asyncio
async def test_cancelled_conditional_operation_propagates() -> None:
    client = Mock()
    client.eval = AsyncMock(side_effect=asyncio.CancelledError())
    backend = ResilientRedisCacheBackend(
        RedisCacheBackend(RedisStateStore(client=client)), Breaker()
    )
    with pytest.raises(asyncio.CancelledError):
        await backend.compare_and_set("key", "owner", "value")


@pytest.mark.asyncio
async def test_breaker_failure_reports_unknown_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quadkit.cache.backends.redis.resilient as module

    class FailingBreaker:
        async def call(self, fn: Any, *args: Any) -> Any:
            await fn(*args)
            raise RuntimeError("private failure after write")

    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    client = FakeRedis()
    state = RedisStateStore(client=client)
    client.entries["key"] = state._serialize_value("token"), 60
    backend = ResilientRedisCacheBackend(RedisCacheBackend(state), FailingBreaker())
    result = await backend.compare_and_set("key", "token", "result", 60)
    assert result.is_err()
    assert "outcome unknown" in str(result.unwrap_err())
    assert "private failure" not in str(result.unwrap_err()) + repr(logger.mock_calls)
    assert client.entries["key"][0] == state._serialize_value("result")
