"""Atomic projection state and cursor contracts on a deterministic CAS backend."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis_projection import RedisRetainedProjection
from quadkit.events.stores.redis_retained import RedisRetainedFeed
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads

pytestmark = pytest.mark.asyncio


class MemoryCAS:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set_if_absent(self, key, value, ttl=None):
        assert ttl is None
        if key in self.data:
            return False
        self.data[key] = value
        return True

    async def compare_and_set(self, key, expected, value, ttl=None):
        assert ttl is None
        if self.data.get(key) != expected:
            return False
        self.data[key] = value
        return True


async def setup():
    store = MemoryCAS()
    feed = RedisRetainedFeed(store, "feed", uuid4())
    await feed.initialize()
    projection = RedisRetainedProjection(feed, store, "projection", uuid4())
    return store, feed, projection


def collect(state, event):
    state["types"].append(event.event_type)
    return state


async def test_advance_one_at_a_time_and_return_detached_state():
    _, feed, projection = await setup()
    await feed.append("a", [Event(event_type="A"), Event(event_type="B")], 0)
    initial = {"types": []}
    await projection.initialize(initial)
    initial["types"].append("outside")
    first = await projection.advance(collect)
    assert first.processed is True
    assert first.snapshot.position == 1
    assert first.snapshot.state == {"types": ["A"]}
    first.snapshot.state["types"].append("outside")
    second = await projection.advance(collect)
    assert second.snapshot.position == 2
    assert second.snapshot.state == {"types": ["A", "B"]}
    idle = await projection.advance(collect)
    assert idle.processed is False
    assert idle.snapshot.position == 2
    assert (await projection.snapshot()).state == {"types": ["A", "B"]}


async def test_initialization_missing_or_wrong_id_never_recreates():
    store, feed, projection = await setup()
    with pytest.raises(EventStoreError, match="missing; reconciliation"):
        await projection.snapshot()
    await projection.initialize({})
    with pytest.raises(EventStoreError, match="already exists"):
        await projection.initialize({})
    wrong_projection = RedisRetainedProjection(feed, store, "projection", uuid4())
    with pytest.raises(EventStoreError, match="identity"):
        await wrong_projection.snapshot()
    other = RedisRetainedFeed(store, "other", uuid4())
    await other.initialize()
    wrong_feed = RedisRetainedProjection(
        other, store, "projection", projection._projection_id
    )
    with pytest.raises(EventStoreError, match="identity"):
        await wrong_feed.snapshot()
    del store.data[projection._key]
    with pytest.raises(EventStoreError, match="missing; reconciliation"):
        await projection.advance(collect)
    assert projection._key not in store.data


@pytest.mark.parametrize(
    "defect", ["position", "negative", "unknown", "identity", "private"]
)
async def test_corrupted_projection_fails_closed(defect):
    store, feed, projection = await setup()
    await projection.initialize({"types": []})
    doc = strict_json_loads(store.data[projection._key])
    if defect == "position":
        doc["position"] = True
    elif defect == "negative":
        doc["position"] = -1
    elif defect == "unknown":
        doc["extra"] = "private"
    elif defect == "identity":
        doc["feed_id"] = str(uuid4())
    else:
        store.data[projection._key] = '{"private secret":'
    if defect != "private":
        store.data[projection._key] = strict_json_dumps(doc)
    with pytest.raises(EventStoreError, match="Invalid Redis projection") as exc:
        await projection.snapshot()
    assert "private" not in str(exc.value)


async def test_ahead_checkpoint_and_missing_feed_are_not_idle():
    store, feed, projection = await setup()
    await projection.initialize({})
    doc = strict_json_loads(store.data[projection._key])
    doc["position"] = 1
    store.data[projection._key] = strict_json_dumps(doc)
    with pytest.raises(EventStoreError, match="ahead"):
        await projection.advance(lambda state, _event: state)
    del store.data[feed._key]
    with pytest.raises(EventStoreError, match="feed is missing"):
        await projection.snapshot()


async def test_reducer_failure_async_result_and_invalid_state_do_not_write():
    store, feed, projection = await setup()
    await feed.append("a", [Event()], 0)
    await projection.initialize({"n": 0})
    before = store.data[projection._key]

    def raises(state, event):
        state["n"] = 5
        raise ValueError("private reducer data")

    with pytest.raises(EventStoreError, match="reducer failed") as exc:
        await projection.advance(raises)
    assert "private" not in str(exc.value)

    async def not_sync(state, event):
        return state

    with pytest.raises(EventStoreError, match="reducer failed"):
        await projection.advance(not_sync)
    with pytest.raises(EventStoreError, match="reducer failed"):
        await projection.advance(lambda _state, _event: {"bad": float("nan")})
    assert store.data[projection._key] == before
    assert (await projection.snapshot()).state == {"n": 0}


async def test_competing_reducers_retry_with_latest_state():
    store, feed, _ = await setup()
    await feed.append("a", [Event(event_type="A"), Event(event_type="B")], 0)
    barrier = asyncio.Barrier(2)

    class Paused:
        hits = 0

        async def get(self, key):
            raw = await store.get(key)
            if self.hits < 2:
                self.hits += 1
                await barrier.wait()
            return raw

        set_if_absent = store.set_if_absent
        compare_and_set = store.compare_and_set

    adapter = Paused()
    projection = RedisRetainedProjection(feed, adapter, "projection", uuid4())
    await projection.initialize({"types": []})
    calls = []

    def reducer(state, event):
        calls.append(event.event_type)
        return collect(state, event)

    outcomes = await asyncio.wait_for(
        asyncio.gather(projection.advance(reducer), projection.advance(reducer)), 5
    )
    assert [item.processed for item in outcomes] == [True, True]
    assert sorted(item.snapshot.position for item in outcomes) == [1, 2]
    assert calls.count("A") == 2
    assert calls.count("B") == 1
    assert (await projection.snapshot()).state == {"types": ["A", "B"]}


async def test_lost_ack_and_cancellation_recover_from_durable_state():
    store, feed, projection = await setup()
    await feed.append("a", [Event(event_type="A"), Event(event_type="B")], 0)
    await projection.initialize({"types": []})
    cas = store.compare_and_set

    async def lost(*args):
        await cas(*args)
        raise OSError("private details")

    store.compare_and_set = lost
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await projection.advance(collect)
    assert "private" not in str(exc.value)
    store.compare_and_set = cas
    assert (await projection.snapshot()).position == 1
    written = asyncio.Event()

    async def delayed(*args):
        result = await cas(*args)
        written.set()
        await asyncio.Event().wait()
        return result

    store.compare_and_set = delayed
    task = asyncio.create_task(projection.advance(collect))
    await asyncio.wait_for(written.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    store.compare_and_set = cas
    final = await projection.snapshot()
    assert final.position == 2
    assert final.state == {"types": ["A", "B"]}
    assert (await projection.advance(collect)).processed is False


async def test_contended_or_malformed_ack_and_size_fail_without_assumed_outcome():
    store, feed, projection = await setup()
    await feed.append("a", [Event()], 0)
    await projection.initialize({})
    before = store.data[projection._key]
    projection._max_attempts = 2
    store.compare_and_set = AsyncMock(return_value=False)
    with pytest.raises(EventStoreError, match="contention limit"):
        await projection.advance(lambda state, _event: state)
    assert store.compare_and_set.await_count == 2
    store.compare_and_set = AsyncMock(return_value=1)
    with pytest.raises(EventStoreError, match="acknowledgement; outcome unknown"):
        await projection.advance(lambda state, _event: state)
    projection._max_state_bytes = 350
    with pytest.raises(EventStoreError, match="size limit"):
        await projection.advance(lambda _state, _event: {"x": "x" * 1000})
    assert store.data[projection._key] == before


async def test_initial_state_validation_and_missing_feed_before_write():
    store, feed, projection = await setup()
    with pytest.raises(EventStoreError, match="Invalid Redis projection state"):
        await projection.initialize({"invalid": UUID(int=1)})
    assert projection._key not in store.data
    del store.data[feed._key]
    with pytest.raises(EventStoreError, match="feed is missing"):
        await projection.initialize({})
    assert projection._key not in store.data


async def test_projection_init_lost_reply_does_not_reset_existing_state():
    store, feed, projection = await setup()
    create = store.set_if_absent

    async def lost(*args):
        await create(*args)
        raise OSError("private")

    store.set_if_absent = lost
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await projection.initialize({"safe": True})
    store.set_if_absent = create
    with pytest.raises(EventStoreError, match="already exists"):
        await projection.initialize({"safe": False})
    assert (await projection.snapshot()).state == {"safe": True}


async def test_projection_deletion_during_cas_cannot_recreate():
    store, feed, projection = await setup()
    await feed.append("a", [Event()], 0)
    await projection.initialize({})

    async def deleted(key, expected, value, ttl=None):
        del store.data[key]
        return False

    store.compare_and_set = deleted
    with pytest.raises(EventStoreError, match="missing; reconciliation"):
        await projection.advance(lambda state, _event: state)
    assert projection._key not in store.data


async def test_restoring_prior_valid_projection_can_repeat_reducer():
    store, feed, projection = await setup()
    await feed.append("a", [Event()], 0)
    await projection.initialize({"n": 0})
    old = store.data[projection._key]
    assert (
        await projection.advance(lambda state, _event: {"n": state["n"] + 1})
    ).snapshot.position == 1
    store.data[projection._key] = old
    # External rollback is indistinguishable from valid state and can replay.
    restored = await projection.advance(lambda state, _event: {"n": state["n"] + 1})
    assert restored.snapshot.position == 1
    assert restored.snapshot.state == {"n": 1}


async def test_constructor_rejects_invalid_ids_and_limits():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "feed", uuid4())
    with pytest.raises(ValueError, match="projection_id"):
        RedisRetainedProjection(feed, state, "p", UUID(int=0))
    with pytest.raises(ValueError, match="max_attempts"):
        RedisRetainedProjection(feed, state, "p", uuid4(), max_attempts=True)
    with pytest.raises(ValueError, match="max_state_bytes"):
        RedisRetainedProjection(feed, state, "p", uuid4(), max_state_bytes=0)
    with pytest.raises(TypeError, match="feed must"):
        RedisRetainedProjection(object(), state, "p", uuid4())


async def test_initialize_snapshots_state_before_first_backend_await():
    store, feed, projection = await setup()
    entered, proceed = asyncio.Event(), asyncio.Event()
    original_get = store.get

    async def paused_get(key):
        entered.set()
        await proceed.wait()
        return await original_get(key)

    store.get = paused_get
    state = {"items": [1]}
    task = asyncio.create_task(projection.initialize(state))
    await asyncio.wait_for(entered.wait(), 5)
    state["items"].append(2)
    proceed.set()
    await asyncio.wait_for(task, 5)
    assert (await projection.snapshot()).state == {"items": [1]}


async def test_detects_feed_identity_mutation_after_binding():
    store, feed, projection = await setup()
    await projection.initialize({})
    other = RedisRetainedFeed(store, "other", uuid4())
    await other.initialize()
    # Simulate accidental reconfiguration of the bound feed object.
    feed._feed_id = other.feed_id
    feed._key = other._key
    with pytest.raises(EventStoreError, match="feed identity changed"):
        await projection.snapshot()


async def test_feed_and_projection_keys_are_not_a_cross_key_transaction():
    store, feed, projection = await setup()
    await feed.append("a", [Event()], 0)
    await projection.initialize({"n": 0})
    original_cas = store.compare_and_set

    async def delete_feed_then_write(*args):
        del store.data[feed._key]
        return await original_cas(*args)

    store.compare_and_set = delete_feed_then_write
    # Feed was valid when read but disappears before the projection CAS.
    result = await projection.advance(lambda state, _event: {"n": state["n"] + 1})
    assert result.snapshot.position == 1
    with pytest.raises(EventStoreError, match="feed is missing"):
        await projection.snapshot()
