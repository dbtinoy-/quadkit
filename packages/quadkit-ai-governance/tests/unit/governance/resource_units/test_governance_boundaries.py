"""Resource accounting and backend errors must not invent success."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from quadkit.ai.governance.exceptions import GovernancePersistenceError
from quadkit.ai.governance.persistence import (
    InMemoryGovernancePersistence,
    RedisGovernancePersistence,
)
from quadkit.ai.governance.resource.registry import ResourceUnitRegistry
from quadkit.ai.governance.resource.tracker import ResourceUnitTracker
from quadkit.contracts.ai.governance.resource_unit import (
    ResourceUnit,
    ResourceWindowKind,
)
from quadkit.contracts.infra.cache.exceptions import CacheError
from quadkit.result import Err

pytestmark = pytest.mark.asyncio


def make_tracker():
    registry = ResourceUnitRegistry()
    registry.register(
        ResourceUnit(
            name="slots",
            unit_kind="count",
            window_kind=ResourceWindowKind.INSTANTANEOUS,
        )
    )
    registry.register(
        ResourceUnit(
            name="requests",
            unit_kind="count",
            window_kind=ResourceWindowKind.SLIDING,
            window=timedelta(seconds=60),
        )
    )
    store = InMemoryGovernancePersistence()
    return ResourceUnitTracker(registry, store, lambda _t, _u: 3), store


async def test_instantaneous_denies_prospective_overshoot_and_accepts_exact_limit():
    tracker, store = make_tracker()
    assert (await tracker.consume("t", "slots", 2)).is_ok()
    assert (await tracker.consume("t", "slots", 2)).is_err()
    assert await store.read_gauge("gauge:t:slots") == 2
    assert (await tracker.consume("t", "slots", 1)).is_ok()
    assert await store.read_gauge("gauge:t:slots") == 3


async def test_sliding_usage_read_does_not_consume_request():
    tracker, store = make_tracker()
    assert (await tracker.consume("t", "requests", 1)).is_ok()
    assert (await tracker.usage("t", "requests")).current == 1
    assert (await tracker.usage("t", "requests")).current == 1
    assert await store.read_requests("sliding:t:requests", 60) == 1
    assert (await tracker.consume("t", "requests", 1)).is_ok()


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("write_gauge", ("key", 1, 60)),
        ("add_calendar_entry", ("key", 1, 60)),
        ("query_calendar", ("key", 0, 2)),
    ],
)
async def test_cache_error_is_never_reported_as_success(method, args):
    cache = AsyncMock()
    cache.get.return_value = Err(CacheError("private"))
    cache.set.return_value = Err(CacheError("private"))
    persistence = RedisGovernancePersistence(cache)
    with pytest.raises(GovernancePersistenceError) as exc:
        await getattr(persistence, method)(*args)
    assert "private" not in str(exc.value)


async def test_native_redis_error_does_not_fall_back_after_possible_mutation():
    cache = AsyncMock()
    cache._client = AsyncMock()
    cache._client.zremrangebyscore.side_effect = OSError("secret")
    cache.get.return_value = None
    cache.set.return_value = None
    with pytest.raises(GovernancePersistenceError) as exc:
        await RedisGovernancePersistence(cache).incr_requests("key", 60)
    assert "secret" not in str(exc.value)
    cache.get.assert_not_awaited()
    cache.set.assert_not_awaited()


async def test_real_memory_tracker_release_and_calendar_work_without_protocol_inheritance():
    registry = ResourceUnitRegistry.from_list(
        [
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
    store = InMemoryGovernancePersistence()
    tracker = ResourceUnitTracker(registry, store, lambda *_: 10)
    assert (await tracker.consume("t", "slots", 2)).is_ok()
    await tracker.release("t", "slots", 1)
    assert (await tracker.usage("t", "slots")).current == 1
    assert (await tracker.consume("t", "days", 2)).is_ok()
    assert (await tracker.usage("t", "days")).current == 2


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True])
async def test_invalid_resource_quantities_fail_before_mutation(value):
    tracker, store = make_tracker()
    with pytest.raises(ValueError, match="finite nonnegative"):
        await tracker.consume("t", "slots", value)
    with pytest.raises(ValueError, match="finite nonnegative"):
        await tracker.release("t", "slots", value)
    with pytest.raises(ValueError, match="finite nonnegative"):
        await tracker.reconcile("t", "slots", value)
    assert await store.read_gauge("gauge:t:slots") == 0


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("incr_requests", ("k", float("nan"))),
        ("add_spend", ("k", float("inf"), 5)),
        ("write_gauge", ("k", 1, 0)),
        ("incr_gauge", ("k", float("nan"), 5)),
        ("add_calendar_entry", ("k", float("inf"), 5)),
        ("query_calendar", ("k", 2, 1)),
    ],
)
async def test_invalid_cache_inputs_fail_before_backend_io(method, args):
    cache = AsyncMock()
    cache._client = None
    cache.client = None
    with pytest.raises(GovernancePersistenceError):
        await getattr(RedisGovernancePersistence(cache), method)(*args)
    cache.get.assert_not_awaited()
    cache.set.assert_not_awaited()


async def test_malformed_cache_write_ack_is_unknown_and_not_success():
    cache = AsyncMock()
    cache.set.return_value = False
    with pytest.raises(GovernancePersistenceError, match="outcome unknown"):
        await RedisGovernancePersistence(cache).write_gauge("k", 1, 5)
    cache.set.assert_awaited_once()


async def test_post_increment_overshoot_reports_failure_without_unsafe_compensation():
    tracker, store = make_tracker()
    store.incr_gauge = AsyncMock(return_value=4)
    result = await tracker.consume("t", "slots", 1)
    assert result.is_err()
    store.incr_gauge.assert_awaited_once()


@pytest.mark.parametrize("amount", [0, 0.5, 2, 100])
async def test_sliding_rejects_unrepresentable_weight_without_counting(amount):
    tracker, store = make_tracker()
    with pytest.raises(ValueError, match="amount must be 1"):
        await tracker.consume("t", "requests", amount)
    assert await store.read_requests("sliding:t:requests", 60) == 0


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, True])
async def test_invalid_quota_cannot_grant_resource(value):
    tracker, store = make_tracker()
    tracker._get_quota = lambda *_: value
    with pytest.raises(ValueError, match="finite nonnegative"):
        await tracker.consume("t", "slots", 1)
    assert await store.read_gauge("gauge:t:slots") == 0


@pytest.mark.parametrize("stored", ["nan", "inf", "-inf"])
async def test_corrupt_cache_numbers_are_rejected(stored):
    cache = AsyncMock()
    cache.get.return_value = stored
    store = RedisGovernancePersistence(cache)
    with pytest.raises(GovernancePersistenceError):
        await store.read_gauge("key")
    with pytest.raises(GovernancePersistenceError):
        await store.get_spend("key")
    with pytest.raises(GovernancePersistenceError):
        await store.query_calendar("key", 0, 1)


@pytest.mark.parametrize("stored", [True, -1, "-1", "1.5"])
async def test_corrupt_fallback_request_counts_are_rejected(stored):
    cache = AsyncMock()
    cache._client = None
    cache.client = None
    cache.get.return_value = stored
    store = RedisGovernancePersistence(cache)
    with pytest.raises(GovernancePersistenceError):
        await store.read_requests("key", 60)
    with pytest.raises(GovernancePersistenceError):
        await store.incr_requests("key", 60)
    cache.set.assert_not_awaited()
