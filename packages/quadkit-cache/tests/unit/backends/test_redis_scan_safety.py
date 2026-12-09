"""Scoped scan deletion must fail closed and honor acknowledgements."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig


def _make(prefix="tenant"):
    store = MagicMock()
    store.keys = AsyncMock(return_value=[])
    store.delete = AsyncMock(return_value=True)
    store.clear = AsyncMock()
    backend = RedisCacheBackend(store, CacheOperationConfig(key_prefix=prefix))
    return backend, store


@pytest.mark.asyncio
async def test_empty_namespace_is_never_cleared():
    backend, store = _make("")
    assert (await backend.clear()).is_err()
    assert (await backend.delete_pattern("*")).is_err()
    store.keys.assert_not_awaited()
    store.delete.assert_not_awaited()
    store.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_scanner_does_not_report_success_or_call_clear():
    backend, store = _make()
    del store.keys
    assert (await backend.clear()).is_err()
    assert (await backend.delete_pattern("*")).is_err()
    store.clear.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response", [None, {"tenant:key"}, ["tenant:a", "other:b"], ["tenant:a", 4]]
)
async def test_bad_scan_results_do_not_delete_anything(response):
    backend, store = _make()
    store.keys.return_value = response
    assert (await backend.delete_pattern("*")).is_err()
    store.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_deduplication_and_acknowledged_counts():
    backend, store = _make("tenant*?")
    store.keys.return_value = ["tenant*?:a", "tenant*?:a", "tenant*?:b"]
    store.delete.side_effect = [True, False]
    result = await backend.delete_pattern("*")
    assert result.unwrap() == 1
    store.keys.assert_awaited_once_with(r"tenant\*\?:*")
    assert store.delete.await_count == 2
    assert backend.get_stats()["evictions"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, 0, 1, "yes"])
async def test_bad_delete_ack_returns_error_not_count(reply):
    backend, store = _make()
    store.keys.return_value = ["tenant:a"]
    store.delete.return_value = reply
    assert (await backend.clear()).is_err()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_key", [b"outer:tenant:\xff", b"other:tenant:key", 42])
async def test_corrupt_state_store_scan_fails_before_deletion(bad_key):
    from quadkit.cache.stores.redis_state import RedisStateStore

    client = MagicMock()

    async def scan_iter(**kwargs):
        yield b"outer:tenant:valid"
        yield bad_key

    client.scan_iter = scan_iter
    client.delete = AsyncMock(return_value=1)
    backend = RedisCacheBackend(
        RedisStateStore(client=client, prefix="outer:"),
        CacheOperationConfig(key_prefix="tenant"),
    )
    assert (await backend.clear()).is_err()
    client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_failure_after_first_reply_is_not_reported_as_success():
    backend, store = _make()
    store.keys.return_value = ["tenant:a", "tenant:b"]
    store.delete.side_effect = [True, RuntimeError("private backend detail")]
    result = await backend.delete_pattern("*")
    assert result.is_err()
    assert store.delete.await_count == 2
    assert "private backend detail" not in str(result.unwrap_err())
