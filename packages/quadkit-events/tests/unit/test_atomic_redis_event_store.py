"""Single-document event CAS, validation, and ambiguous outcomes."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from quadkit.events.exceptions import ConcurrencyError, EventStoreError
from quadkit.events.messages.event import Event, IntegrationEvent
from quadkit.events.stores.redis_atomic import AtomicRedisEventStore
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads


class MemoryCAS:
    def __init__(self):
        self.data = {}
        self.barrier = None
        self.barrier_hits = 0

    async def get(self, key):
        value = self.data.get(key)
        if self.barrier is not None and self.barrier_hits < 2:
            self.barrier_hits += 1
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


@pytest.mark.asyncio
async def test_roundtrip_compaction_and_explicit_cursor_guard():
    backend = MemoryCAS()
    store = AtomicRedisEventStore(backend, "ns")
    identity = uuid4()
    original = Event(event_id=identity, event_type="Created", data={"nested": [1]})
    assert await store.append("a", [original], 0) == 1
    assert await store.append("b", [Event(event_type="B")], 0) == 1
    assert await store.append("a", [Event(event_type="Next")], 1) == 2
    loaded = await store.read("a")
    assert loaded[0].event_id == identity
    assert loaded[0].data == {"nested": [1]}
    assert loaded[0].version == 1
    assert loaded[0].sequence_number == 1
    assert loaded[1].sequence_number == 3
    assert original.version == 0
    assert original.sequence_number is None
    assert [event.sequence_number async for event in store.stream_all()] == [1, 2, 3]
    assert [event.event_type async for event in store.stream_by_type(["B"], 0)] == ["B"]
    assert await store.compact("a", 1) == 1
    assert (await store.read("a"))[0].version == 2
    assert await store.compact("a", 2) == 1
    assert await store.get_stream_version("a") == 2
    assert await store.stream_exists("a")
    info = await store.get_stream_info("a")
    assert info is not None
    assert info.version == 2
    assert info.event_count == 0
    assert info.created_at is None
    assert [event.sequence_number for event in await store.read_all(2, 1)] == [2]
    assert await store.append("a", [Event()], 2) == 3
    assert (await store.read("a"))[0].sequence_number == 4
    with pytest.raises(EventStoreError, match="cursor can skip"):
        await anext(store.subscribe())


@pytest.mark.asyncio
@pytest.mark.parametrize("same_stream", [True, False])
async def test_contended_cas_preserves_committed_writes(same_stream):
    backend = MemoryCAS()
    backend.barrier = asyncio.Barrier(2)
    store = AtomicRedisEventStore(backend, "ns")
    results = await asyncio.gather(
        store.append("a", [Event(event_type="one")], 0),
        store.append("a" if same_stream else "b", [Event(event_type="two")], 0),
        return_exceptions=True,
    )
    if same_stream:
        assert sum(result == 1 for result in results) == 1
        assert sum(isinstance(result, ConcurrencyError) for result in results) == 1
        assert len(await store.read("a")) == 1
    else:
        assert results == [1, 1]
        assert [event.sequence_number async for event in store.stream_all()] == [1, 2]
        assert len(await store.read("a")) == len(await store.read("b")) == 1


@pytest.mark.asyncio
async def test_no_expected_version_retries_against_latest_state():
    backend = MemoryCAS()
    backend.barrier = asyncio.Barrier(2)
    store = AtomicRedisEventStore(backend, "ns")
    results = await asyncio.gather(
        store.append("a", [Event()]), store.append("a", [Event()])
    )
    assert sorted(results) == [1, 2]
    assert [event.version for event in await store.read("a")] == [1, 2]


@pytest.mark.asyncio
async def test_compaction_racing_append_cannot_resurrect_or_drop_events():
    backend = MemoryCAS()
    store = AtomicRedisEventStore(backend, "ns")
    await store.append("a", [Event(), Event()], 0)
    backend.barrier = asyncio.Barrier(2)
    results = await asyncio.gather(
        store.compact("a", 1), store.append("a", [Event()], 2)
    )
    assert results == [1, 3]
    assert [event.version for event in await store.read("a")] == [2, 3]


@pytest.mark.asyncio
async def test_ambiguous_reply_does_not_prove_write_failed():
    backend = MemoryCAS()
    actual = backend.set_if_absent

    async def lost(*args):
        await actual(*args)
        raise OSError("secret backend detail")

    backend.set_if_absent = lost
    store = AtomicRedisEventStore(backend, "ns")
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await store.append("a", [Event()], 0)
    assert "secret" not in str(exc.value)
    assert exc.value.__suppress_context__
    assert await store.get_stream_version("a") == 1
    with pytest.raises(ConcurrencyError):
        await store.append("a", [Event()], 0)


@pytest.mark.asyncio
async def test_cancellation_after_effect_leaves_unknown_outcome():
    backend = MemoryCAS()
    actual = backend.set_if_absent
    committed = asyncio.Event()

    async def delayed(*args):
        await actual(*args)
        committed.set()
        await asyncio.Event().wait()

    backend.set_if_absent = delayed
    store = AtomicRedisEventStore(backend, "ns")
    task = asyncio.create_task(store.append("a", [Event()], 0))
    await committed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.get_stream_version("a") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [None, 1, "true"])
async def test_malformed_atomic_ack_is_unknown(ack):
    backend = MemoryCAS()
    backend.set_if_absent = AsyncMock(return_value=ack)
    with pytest.raises(EventStoreError, match="acknowledgement; outcome unknown"):
        await AtomicRedisEventStore(backend, "ns").append("a", [Event()])


@pytest.mark.asyncio
async def test_contention_limit_and_payload_limit_before_write():
    backend = MemoryCAS()
    backend.set_if_absent = AsyncMock(return_value=False)
    store = AtomicRedisEventStore(backend, "ns", max_attempts=2)
    with pytest.raises(EventStoreError, match="contention"):
        await store.append("a", [Event()])
    assert backend.set_if_absent.await_count == 2
    backend.set_if_absent.reset_mock()
    small = AtomicRedisEventStore(backend, "ns", max_state_bytes=100)
    with pytest.raises(EventStoreError, match="size limit"):
        await small.append("a", [Event(data={"message": "x" * 400})])
    backend.set_if_absent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        IntegrationEvent(),
        Event(data={"bad": uuid4()}),
        Event(data={"bad": float("nan")}),
        Event(occurred_at=datetime(2024, 1, 1)),
    ],
)
async def test_unsupported_event_rejected_before_backend_access(event):
    backend = MemoryCAS()
    backend.get = AsyncMock()
    with pytest.raises(EventStoreError, match="Could not encode"):
        await AtomicRedisEventStore(backend, "ns").append("a", [event])
    backend.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defect",
    ["duplicate", "gap", "counter", "missing", "private", "oversize", "missing_field"],
)
async def test_corrupt_snapshot_fails_closed(defect):
    backend = MemoryCAS()
    store = AtomicRedisEventStore(backend, "ns")
    await store.append("a", [Event(), Event()], 0)
    await store.append("b", [Event()], 0)
    doc = strict_json_loads(backend.data[store._key])
    if defect == "duplicate":
        doc["streams"]["b"]["events"][0]["sequence_number"] = 1
    elif defect == "gap":
        doc["streams"]["a"]["events"][0]["version"] = 3
    elif defect == "counter":
        doc["sequence"] = 10
    elif defect == "missing":
        del doc["streams"]["a"]
    elif defect == "missing_field":
        del doc["streams"]["a"]["events"][0]["actor_id"]
    elif defect == "private":
        doc["streams"]["a"]["events"][0]["event_id"] = "private secret"
    else:
        doc["private"] = "x" * 1000
    backend.data[store._key] = strict_json_dumps(doc)
    if defect == "oversize":
        store._max_state_bytes = 100
    with pytest.raises(
        EventStoreError, match="Invalid atomic Redis event document"
    ) as exc:
        await store.read("a")
    assert "private secret" not in str(exc.value)


@pytest.mark.parametrize("bad", [0, -1, True, "1"])
def test_invalid_limits_rejected(bad):
    with pytest.raises(ValueError, match="max_attempts"):
        AtomicRedisEventStore(MemoryCAS(), "ns", max_attempts=bad)
    with pytest.raises(ValueError, match="max_state_bytes"):
        AtomicRedisEventStore(MemoryCAS(), "ns", max_state_bytes=bad)


@pytest.mark.asyncio
async def test_invalid_requests_fail_before_access():
    backend = MemoryCAS()
    backend.get = AsyncMock()
    store = AtomicRedisEventStore(backend, "ns")
    with pytest.raises(ValueError, match="stream_id"):
        await store.append(" ", [Event()])
    with pytest.raises(ValueError, match="expected_version"):
        await store.append("a", [Event()], True)
    with pytest.raises(ValueError, match="limit"):
        await store.read("a", limit=0)
    with pytest.raises(ValueError, match="Partitioned"):
        await anext(store.stream_all(partition=0, total_partitions=2))
    backend.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_append_snapshots_mutable_event_before_first_await():
    backend = MemoryCAS()
    entered, resume = asyncio.Event(), asyncio.Event()
    get = backend.get

    async def paused(key):
        entered.set()
        await resume.wait()
        return await get(key)

    backend.get = paused
    event = Event(data={"items": [1]})
    store = AtomicRedisEventStore(backend, "ns")
    task = asyncio.create_task(store.append("a", [event]))
    await entered.wait()
    event.data["items"].append(2)
    resume.set()
    await task
    result = await store.read("a")
    assert result[0].data == {"items": [1]}
    result[0].data["items"].append(3)
    assert (await store.read("a"))[0].data == {"items": [1]}


@pytest.mark.asyncio
async def test_lost_cas_ack_and_max_version_load_validate_state():
    backend = MemoryCAS()
    store = AtomicRedisEventStore(backend, "ns")
    await store.append("a", [Event()], 0)
    actual = backend.compare_and_set

    async def lost(*args):
        await actual(*args)
        raise OSError("private")

    backend.compare_and_set = lost
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await store.append("a", [Event()], 1)
    assert await store.get_stream_version("a") == 2
    backend.data[store._key] = "not json"
    with pytest.raises(EventStoreError, match="Invalid atomic Redis event document"):
        await store.load("a", 2**63 - 1)
