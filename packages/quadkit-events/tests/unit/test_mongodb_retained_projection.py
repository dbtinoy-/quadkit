"""MongoDB projection identities, pure reducers and unknown outcome boundaries."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.mongodb.retained_feed import MongoRetainedFeed
from quadkit.events.stores.mongodb.retained_projection import (
    MongoProjectionSnapshot,
    MongoProjectionStep,
    MongoRetainedProjection,
)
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
    state = MemoryCAS()
    feed = MongoRetainedFeed(state, "feed", uuid4())
    await feed.initialize()
    projection = MongoRetainedProjection(feed, state, "projection", uuid4())
    return state, feed, projection


def reduce(state, event):
    state["types"].append(event.event_type)
    return state


async def test_projection_replays_snapshot_and_detaches_values():
    _, feed, projection = await setup()
    await feed.append("a", [Event(event_type="A"), Event(event_type="B")], 0)
    initial = {"types": []}
    await projection.initialize(initial)
    initial["types"].append("outside")
    step = await projection.advance(reduce)
    assert type(step) is MongoProjectionStep
    assert type(step.snapshot) is MongoProjectionSnapshot
    assert step.processed is True
    assert step.snapshot.position == 1
    step.snapshot.state["types"].append("outside")
    result = await projection.advance(reduce)
    assert result.snapshot.position == 2
    assert result.snapshot.state == {"types": ["A", "B"]}
    idle = await projection.advance(reduce)
    assert idle.processed is False
    assert (await projection.snapshot()).state == {"types": ["A", "B"]}


async def test_formats_keys_ids_and_backend_types_are_not_interchangeable():
    state = MemoryCAS()
    feed_id, proj_id = uuid4(), uuid4()
    mongo_feed = MongoRetainedFeed(state, "same", feed_id)
    redis_feed = RedisRetainedFeed(state, "same", feed_id)
    await mongo_feed.initialize()
    await redis_feed.initialize()
    mongo = MongoRetainedProjection(mongo_feed, state, "same", proj_id)
    redis = RedisRetainedProjection(redis_feed, state, "same", proj_id)
    with pytest.raises(TypeError, match="feed must"):
        RedisRetainedProjection(mongo_feed, state, "same", proj_id)
    with pytest.raises(TypeError, match="feed must"):
        MongoRetainedProjection(redis_feed, state, "same", proj_id)
    await mongo.initialize({})
    await redis.initialize({})
    assert mongo._key != redis._key
    mongo_record = state.data[mongo._key]
    state.data[mongo._key] = state.data[redis._key]
    with pytest.raises(EventStoreError, match="identity"):
        await mongo.snapshot()
    state.data[mongo._key] = mongo_record
    with pytest.raises(EventStoreError, match="identity"):
        await MongoRetainedProjection(mongo_feed, state, "same", uuid4()).snapshot()
    with pytest.raises(EventStoreError, match="already exists"):
        await mongo.initialize({"different": True})


@pytest.mark.parametrize(
    "defect", ["identity", "position", "extra", "missing", "malformed"]
)
async def test_corrupt_projection_fails_closed(defect):
    state, _, projection = await setup()
    await projection.initialize({"n": 0})
    record = strict_json_loads(state.data[projection._key])
    if defect == "identity":
        record["feed_id"] = str(uuid4())
    elif defect == "position":
        record["position"] = -1
    elif defect == "extra":
        record["private"] = "secret"
    elif defect == "missing":
        del state.data[projection._key]
    else:
        state.data[projection._key] = '{"secret":'
    if defect not in ("missing", "malformed"):
        state.data[projection._key] = strict_json_dumps(record)
    with pytest.raises(EventStoreError, match="MongoDB projection") as exc:
        await projection.snapshot()
    assert "secret" not in str(exc.value)


async def test_reducer_failures_size_and_contended_writes_leave_record():
    state, feed, projection = await setup()
    await feed.append("a", [Event()], 0)
    await projection.initialize({"n": 0})
    before = state.data[projection._key]

    def broken(data, event):
        data["n"] = 9
        raise ValueError("private reducer")

    with pytest.raises(EventStoreError, match="reducer failed") as exc:
        await projection.advance(broken)
    assert "private" not in str(exc.value)

    async def invalid_async(data, event):
        return data

    with pytest.raises(EventStoreError, match="reducer failed"):
        await projection.advance(invalid_async)
    with pytest.raises(EventStoreError, match="reducer failed"):
        await projection.advance(lambda _data, _event: {"n": float("nan")})
    projection._max_state_bytes = 400
    with pytest.raises(EventStoreError, match="size limit"):
        await projection.advance(lambda _data, _event: {"x": "x" * 1000})
    projection._max_attempts = 2
    state.compare_and_set = AsyncMock(return_value=False)
    with pytest.raises(EventStoreError, match="contention"):
        await projection.advance(lambda data, _event: data)
    assert state.compare_and_set.await_count == 2
    assert state.data[projection._key] == before


async def test_competing_workers_retry_pure_reducer_on_new_state():
    state, feed, projection = await setup()
    await feed.append("a", [Event(event_type="A"), Event(event_type="B")])
    await projection.initialize({"types": []})
    original_get = state.get
    barrier = asyncio.Barrier(2)
    hits = 0

    async def paused(key):
        nonlocal hits
        raw = await original_get(key)
        if key == projection._key and hits < 2:
            hits += 1
            await barrier.wait()
        return raw

    state.get = paused
    calls = []

    def apply(data, event):
        calls.append(event.event_type)
        return reduce(data, event)

    outcomes = await asyncio.wait_for(
        asyncio.gather(projection.advance(apply), projection.advance(apply)), 5
    )
    assert sorted(item.snapshot.position for item in outcomes) == [1, 2]
    assert calls.count("A") == 2
    assert calls.count("B") == 1
    assert (await projection.snapshot()).state == {"types": ["A", "B"]}


async def test_lost_reply_and_cancellation_after_cas_are_reconciled():
    state, feed, projection = await setup()
    await feed.append("a", [Event(event_type="A"), Event(event_type="B")])
    await projection.initialize({"types": []})
    cas = state.compare_and_set

    async def lost(*args):
        await cas(*args)
        raise OSError("private details")

    state.compare_and_set = lost
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await projection.advance(reduce)
    assert "private" not in str(exc.value)
    state.compare_and_set = cas
    assert (await projection.snapshot()).position == 1
    written = asyncio.Event()

    async def delayed(*args):
        result = await cas(*args)
        written.set()
        await asyncio.Event().wait()
        return result

    state.compare_and_set = delayed
    task = asyncio.create_task(projection.advance(reduce))
    await asyncio.wait_for(written.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state.compare_and_set = cas
    final = await projection.snapshot()
    assert final.position == 2
    assert final.state == {"types": ["A", "B"]}


async def test_feed_removal_between_read_and_cas_is_not_atomic():
    state, feed, projection = await setup()
    await feed.append("a", [Event()])
    await projection.initialize({"n": 0})
    original = state.compare_and_set

    async def deleted(*args):
        del state.data[feed._key]
        return await original(*args)

    state.compare_and_set = deleted
    step = await projection.advance(lambda data, _event: {"n": data["n"] + 1})
    assert step.snapshot.position == 1
    with pytest.raises(EventStoreError, match="feed is missing"):
        await projection.snapshot()


async def test_parameters_are_strict_and_bound_to_feed():
    state, feed, projection = await setup()
    with pytest.raises(ValueError, match="projection_id"):
        MongoRetainedProjection(feed, state, "p", UUID(int=0))
    with pytest.raises(ValueError, match="max_state_bytes"):
        MongoRetainedProjection(
            feed, state, "p", uuid4(), max_state_bytes=15 * 1024 * 1024 + 1
        )
    with pytest.raises(ValueError, match="max_attempts"):
        MongoRetainedProjection(feed, state, "p", uuid4(), max_attempts=True)
    with pytest.raises(EventStoreError, match="Invalid MongoDB projection state"):
        await projection.initialize({"invalid": uuid4()})
    assert projection._key not in state.data


async def test_ahead_position_and_missing_feed_fail_closed():
    state, feed, projection = await setup()
    await projection.initialize({})
    record = strict_json_loads(state.data[projection._key])
    record["position"] = 1
    state.data[projection._key] = strict_json_dumps(record)
    with pytest.raises(EventStoreError):
        await projection.snapshot()
    with pytest.raises(EventStoreError):
        await projection.advance(lambda data, _event: data)
    del state.data[feed._key]
    fresh = MongoRetainedProjection(feed, state, "new", uuid4())
    with pytest.raises(EventStoreError, match="feed is missing"):
        await fresh.initialize({})
    assert fresh._key not in state.data


async def test_invalid_acknowledgements_are_unknown_outcomes():
    state, feed, projection = await setup()
    await feed.append("a", [Event()])
    state.set_if_absent = AsyncMock(return_value=1)
    with pytest.raises(EventStoreError, match="acknowledgement; outcome unknown"):
        await projection.initialize({})
    state.set_if_absent = MemoryCAS.set_if_absent.__get__(state)
    await projection.initialize({})
    state.compare_and_set = AsyncMock(return_value=None)
    with pytest.raises(EventStoreError, match="acknowledgement; outcome unknown"):
        await projection.advance(lambda data, _event: data)


async def test_public_exports():
    from quadkit.events import MongoProjectionSnapshot as PublicSnapshot
    from quadkit.events import MongoProjectionStep as PublicStep
    from quadkit.events import MongoRetainedProjection as PublicProjection
    from quadkit.events.stores import MongoRetainedProjection as StoreProjection

    assert PublicSnapshot is MongoProjectionSnapshot
    assert PublicStep is MongoProjectionStep
    assert PublicProjection is StoreProjection is MongoRetainedProjection
