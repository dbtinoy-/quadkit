"""Retained single-key feed identity, completeness, and failure boundaries."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis_retained import RedisRetainedFeed
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads

pytestmark = pytest.mark.asyncio


class MemoryCAS:
    def __init__(self):
        self.data = {}
        self.barrier = None
        self.hits = 0

    async def get(self, key):
        value = self.data.get(key)
        if self.barrier is not None and self.hits < 2:
            self.hits += 1
            await self.barrier.wait()
        return value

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


async def test_fresh_feed_requires_initialization_and_never_implicitly_recreates():
    state, feed_id = MemoryCAS(), uuid4()
    feed = RedisRetainedFeed(state, "ns", feed_id)
    with pytest.raises(EventStoreError, match="missing; reconciliation"):
        await feed.append("a", [Event()])
    await feed.initialize()
    with pytest.raises(EventStoreError, match="already exists"):
        await feed.initialize()
    assert await feed.append("a", [Event(event_type="One")]) == 1
    assert await feed.append("b", [Event(event_type="Two")]) == 1
    page = await feed.read_page(0, 1)
    assert page.feed_id == feed_id
    assert page.after_position == 0
    assert page.highwater == 2
    assert [e.sequence_number for e in page.events] == [1]
    assert [e.sequence_number for e in (await feed.read_page(1)).events] == [2]
    with pytest.raises(EventStoreError, match="ahead"):
        await feed.read_page(3)
    with pytest.raises(EventStoreError, match="ahead"):
        await anext(feed.stream_all(3))
    with pytest.raises(EventStoreError, match="compaction"):
        await feed.compact("a", 1)
    with pytest.raises(EventStoreError, match="cursor can skip"):
        await anext(feed.subscribe())
    del state.data[feed._key]
    with pytest.raises(EventStoreError, match="missing; reconciliation"):
        await feed.append("a", [Event()])
    assert feed._key not in state.data


async def test_mismatched_feed_id_and_other_formats_fail_closed():
    state, feed_id = MemoryCAS(), uuid4()
    feed = RedisRetainedFeed(state, "ns", feed_id)
    await feed.initialize()
    wrong = RedisRetainedFeed(state, "ns", uuid4())
    with pytest.raises(EventStoreError, match="identity"):
        await wrong.read_page()
    doc = strict_json_loads(state.data[feed._key])
    doc["format"] = "quadkit.atomic-redis-events.v1"
    state.data[feed._key] = strict_json_dumps(doc)
    with pytest.raises(EventStoreError, match="identity"):
        await feed.read_page()


@pytest.mark.parametrize(
    "defect",
    ["remove", "duplicate", "bad_version", "counter", "truncated", "extra", "private"],
)
async def test_incomplete_or_corrupt_history_fails_before_page(defect):
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    await feed.initialize()
    await feed.append("a", [Event(), Event()])
    await feed.append("b", [Event()])
    doc = strict_json_loads(state.data[feed._key])
    if defect == "remove":
        doc["streams"]["a"]["events"].pop(0)
    elif defect == "duplicate":
        doc["streams"]["b"]["events"][0]["sequence_number"] = 1
    elif defect == "bad_version":
        doc["streams"]["a"]["events"][0]["version"] = 2
    elif defect == "counter":
        doc["sequence"] = 5
    elif defect == "truncated":
        doc["streams"]["a"]["events"].clear()
    elif defect == "extra":
        doc["secret"] = "private"
    else:
        doc["streams"]["a"]["events"][0]["event_id"] = "private detail"
    state.data[feed._key] = strict_json_dumps(doc)
    with pytest.raises(EventStoreError, match="Invalid retained") as exc:
        await feed.read_page(2)
    assert "private" not in str(exc.value)


async def test_two_writers_cas_and_monotonic_pages():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    await feed.initialize()
    state.barrier = asyncio.Barrier(2)
    assert await asyncio.wait_for(
        asyncio.gather(
            feed.append("a", [Event(event_type="a")], 0),
            feed.append("b", [Event(event_type="b")], 0),
        ),
        5,
    ) == [1, 1]
    first = await feed.read_page(0, 1)
    assert first.highwater == 2
    assert [event.sequence_number for event in first.events] == [1]
    await feed.append("c", [Event(event_type="c")], 0)
    second = await feed.read_page(1, 10)
    assert second.highwater == 3
    assert [event.sequence_number for event in second.events] == [2, 3]


async def test_key_deleted_during_cas_does_not_reinitialize():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    await feed.initialize()
    await feed.append("a", [Event()], 0)

    async def deleted(key, expected, value, ttl=None):
        del state.data[key]
        return False

    state.compare_and_set = deleted
    with pytest.raises(EventStoreError, match="missing; reconciliation"):
        await feed.append("a", [Event()], 1)
    assert feed._key not in state.data


async def test_ambiguous_initialize_and_append_must_be_reconciled():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    initial = state.set_if_absent

    async def lost(*args):
        await initial(*args)
        raise OSError("private detail")

    state.set_if_absent = lost
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await feed.initialize()
    assert "private" not in str(exc.value)
    state.set_if_absent = initial
    with pytest.raises(EventStoreError, match="already exists"):
        await feed.initialize()
    assert (await feed.read_page()).highwater == 0
    cas = state.compare_and_set

    async def lost_cas(*args):
        await cas(*args)
        raise OSError("private detail")

    state.compare_and_set = lost_cas
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await feed.append("a", [Event(event_type="written")], 0)
    assert (await feed.read_page()).events[0].event_type == "written"


async def test_parameters_fail_before_io():
    state = MemoryCAS()
    state.get = AsyncMock()
    with pytest.raises(ValueError, match="feed_id"):
        RedisRetainedFeed(state, "ns", UUID(int=0))
    feed = RedisRetainedFeed(state, "ns", uuid4())
    for position in (-1, True, 2**63):
        with pytest.raises(ValueError, match="after_position"):
            await feed.read_page(position)
    for limit in (0, True, 10001):
        with pytest.raises(ValueError, match="limit"):
            await feed.read_page(0, limit)
    state.get.assert_not_awaited()


async def test_a_page_is_one_snapshot_even_when_append_finishes_before_it_returns():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    await feed.initialize()
    await feed.append("a", [Event()], 0)
    get = state.get
    captured, resume = asyncio.Event(), asyncio.Event()
    paused = False

    async def delayed(key):
        nonlocal paused
        value = await get(key)
        if not paused:
            paused = True
            captured.set()
            await resume.wait()
        return value

    state.get = delayed
    task = asyncio.create_task(feed.read_page())
    await asyncio.wait_for(captured.wait(), 5)
    await feed.append("b", [Event()], 0)
    resume.set()
    page = await asyncio.wait_for(task, 5)
    assert page.highwater == 1
    assert [e.sequence_number for e in page.events] == [1]
    later = await feed.read_page(1)
    assert later.highwater == 2
    assert [e.sequence_number for e in later.events] == [2]


async def test_cancelled_write_after_cas_is_ambiguous():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    await feed.initialize()
    cas = state.compare_and_set
    written = asyncio.Event()

    async def delayed(*args):
        result = await cas(*args)
        written.set()
        await asyncio.Event().wait()
        return result

    state.compare_and_set = delayed
    task = asyncio.create_task(feed.append("a", [Event()], 0))
    await asyncio.wait_for(written.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await feed.read_page()).highwater == 1


async def test_concurrent_initialization_accepts_one_epoch_only():
    state = MemoryCAS()
    a, b = (
        RedisRetainedFeed(state, "ns", uuid4()),
        RedisRetainedFeed(state, "ns", uuid4()),
    )
    outcomes = await asyncio.gather(
        a.initialize(), b.initialize(), return_exceptions=True
    )
    assert sum(value is None for value in outcomes) == 1
    assert sum(isinstance(value, EventStoreError) for value in outcomes) == 1
    winner, other = (a, b) if outcomes[0] is None else (b, a)
    assert (await winner.read_page()).highwater == 0
    with pytest.raises(EventStoreError, match="identity"):
        await other.read_page()


async def test_size_limit_rejects_batch_without_partial_write():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4(), max_state_bytes=700)
    await feed.initialize()
    before = state.data[feed._key]
    with pytest.raises(EventStoreError, match="size limit"):
        await feed.append("a", [Event(), Event(data={"large": "x" * 900})], 0)
    assert state.data[feed._key] == before
    assert (await feed.read_page()).highwater == 0


async def test_restoring_older_valid_same_uuid_can_be_undetectable():
    state = MemoryCAS()
    feed = RedisRetainedFeed(state, "ns", uuid4())
    await feed.initialize()
    await feed.append("a", [Event()], 0)
    old = state.data[feed._key]
    await feed.append("a", [Event()], 1)
    assert (await feed.read_page(1)).highwater == 2
    state.data[feed._key] = old
    # A checkpoint at 1 cannot distinguish this rollback from an idle feed.
    restored = await feed.read_page(1)
    assert restored.highwater == 1
    assert restored.events == ()
    with pytest.raises(EventStoreError, match="ahead"):
        await feed.read_page(2)
