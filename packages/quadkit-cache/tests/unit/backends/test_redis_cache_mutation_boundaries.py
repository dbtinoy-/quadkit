"""Redis cache must not fabricate write or deletion acknowledgements."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig


def _backend():
    store = MagicMock()
    store.set = AsyncMock(return_value=None)
    store.delete = AsyncMock(return_value=True)
    store.exists = AsyncMock(return_value=True)
    return RedisCacheBackend(
        store, CacheOperationConfig(default_ttl=30, key_prefix="scope")
    ), store


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, 2_147_483_648])
async def test_bad_ttl_fails_before_single_or_bulk_write(ttl):
    backend, store = _backend()
    assert (await backend.set("a", "x", ttl)).is_err()
    assert (await backend.set_many({"a": "x"}, ttl)).is_err()
    store.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [True, False, 0, "ok"])
async def test_invalid_write_ack_is_not_success(reply):
    backend, store = _backend()
    store.set.return_value = reply
    assert (await backend.set("a", "x")).is_err()
    assert (await backend.set_many({"a": "x"})).is_err()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, 0, 1, "true"])
async def test_invalid_delete_and_exists_replies_are_errors(reply):
    backend, store = _backend()
    store.delete.return_value = reply
    store.exists.return_value = reply
    assert (await backend.delete("private")).is_err()
    assert (await backend.delete_many(["private"])).is_err()
    assert (await backend.exists("private")).is_err()


@pytest.mark.asyncio
async def test_bulk_calls_state_protocol_not_raw_pipeline():
    backend, store = _backend()
    store.delete.side_effect = [True, False, True]
    result = await backend.set_many({"a": {"v": 1}, "b": None})
    assert result.is_ok()
    assert store.set.await_args_list[0].args == ("scope:a", {"v": 1}, 30)
    assert store.set.await_args_list[1].args == ("scope:b", None, 30)
    assert (await backend.delete_many(["a", "missing", "b"])).unwrap() == 2
    store.pipeline.assert_not_called()
    store.get.assert_not_called()


@pytest.mark.asyncio
async def test_failure_after_first_write_is_not_reported_as_success():
    backend, store = _backend()
    store.set.side_effect = [None, RuntimeError("sensitive")]
    result = await backend.set_many({"a": 1, "b": 2})
    assert result.is_err()
    assert store.set.await_count == 2
    assert "sensitive" not in str(result.unwrap_err())


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{"scope:other": "secret"}, ["not-a-map"], None])
async def test_bulk_read_rejects_unrequested_or_malformed_records(response):
    backend, store = _backend()
    store.get_many = AsyncMock(return_value=response)
    assert (await backend.get_many(["a"])).is_err()


@pytest.mark.asyncio
async def test_bulk_read_deduplicates_requests_and_counts_unique_keys():
    backend, store = _backend()
    store.get_many = AsyncMock(return_value={"scope:a": None})
    assert (await backend.get_many(["a", "a", "missing"])).unwrap() == {"a": None}
    store.get_many.assert_awaited_once_with(["scope:a", "scope:missing"])
    assert backend._metrics.hits == 1
    assert backend._metrics.misses == 1
