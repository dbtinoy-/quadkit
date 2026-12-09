"""Real backend governance request reads and accounting recovery boundaries."""

from datetime import timedelta
import os
from uuid import uuid4

import pytest

from quadkit.ai.governance.persistence import (
    DatabaseGovernancePersistence,
    RedisGovernancePersistence,
)
from quadkit.ai.governance.resource.registry import ResourceUnitRegistry
from quadkit.ai.governance.resource.tracker import ResourceUnitTracker
from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.contracts.ai.governance.resource_unit import (
    ResourceUnit,
    ResourceWindowKind,
)
from quadkit.sql.providers.sqlite_provider import SQLiteProvider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def tracker_for(store):
    registry = ResourceUnitRegistry.from_list(
        [
            ResourceUnit(
                name="calls",
                unit_kind="count",
                window_kind=ResourceWindowKind.SLIDING,
                window=timedelta(seconds=60),
            ),
            ResourceUnit(
                name="slots",
                unit_kind="count",
                window_kind=ResourceWindowKind.INSTANTANEOUS,
            ),
            ResourceUnit(
                name="days",
                unit_kind="count",
                window_kind=ResourceWindowKind.CALENDAR,
                window=timedelta(days=1),
            ),
        ]
    )
    return ResourceUnitTracker(registry, store, lambda *_: 5)


async def exercise_tracker(tracker):
    assert (await tracker.consume("t", "calls", 1)).is_ok()
    assert (await tracker.usage("t", "calls")).current == 1
    assert (await tracker.usage("t", "calls")).current == 1
    assert (await tracker.consume("t", "slots", 2)).is_ok()
    await tracker.release("t", "slots", 1)
    assert (await tracker.usage("t", "slots")).current == 1
    assert (await tracker.consume("t", "days", 2)).is_ok()
    assert (await tracker.usage("t", "days")).current == 2


async def test_sqlite_tracker_read_and_convenience_operations(tmp_path):
    provider = SQLiteProvider(str(tmp_path / "governance.db"))
    await provider.connect()
    try:
        await exercise_tracker(tracker_for(DatabaseGovernancePersistence(provider)))
    finally:
        await provider.disconnect()


async def test_redis_cache_tracker_read_and_convenience_operations():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    prefix = f"governance-test-{uuid4().hex}"
    cache = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    try:
        await exercise_tracker(tracker_for(RedisGovernancePersistence(cache)))
    finally:
        async for key in client.scan_iter(match=f"{prefix}:*"):
            await client.delete(key)
        await client.aclose()


async def test_native_redis_identical_timestamps_count_separately(monkeypatch):
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    key = uuid4().hex

    class NativeCache:
        _client = client

    store = RedisGovernancePersistence(NativeCache())
    monkeypatch.setattr(
        "quadkit.ai.governance.persistence.redis_backend.time.time", lambda: 1234567.0
    )
    try:
        assert await store.incr_requests(key, 60) == 1
        assert await store.incr_requests(key, 60) == 2
        assert await store.read_requests(key, 60) == 2
        assert await store.read_requests(key, 60) == 2
    finally:
        await client.delete(f"ai:gov:req:{key}")
        await client.aclose()
