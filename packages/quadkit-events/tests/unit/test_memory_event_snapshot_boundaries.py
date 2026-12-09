"""Memory event records must not expose ordinary mutable payloads by reference."""

from dataclasses import dataclass
from typing import Any

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.memory import InMemoryEventStore


@dataclass(frozen=True, kw_only=True)
class PayloadEvent(Event):
    payload: dict[str, Any]


@pytest.mark.asyncio
async def test_append_read_and_streams_are_independent_snapshots():
    store = InMemoryEventStore()
    data = {"items": [{"value": 1}]}
    event = PayloadEvent(payload=data)
    await store.append("s", [event])
    data["items"][0]["value"] = 2
    first = (await store.read("s"))[0]
    assert first.payload == {"items": [{"value": 1}]}
    first.payload["items"].append({"value": 3})
    object.__setattr__(first, "sequence_number", 100)
    all_events = [item async for item in store.stream_all()]
    assert all_events[0].payload == {"items": [{"value": 1}]}
    assert all_events[0].sequence_number == 1
    all_events[0].payload["items"][0]["value"] = 4
    typed = [
        item async for item in store.stream_by_type(["PayloadEvent", "PayloadEvent"])
    ]
    assert len(typed) == 1
    assert typed[0].payload == {"items": [{"value": 1}]}
    typed[0].payload["items"].clear()
    assert (await store.read("s"))[0].payload == {"items": [{"value": 1}]}


class FailingCopy:
    def __deepcopy__(self, memo):
        raise RuntimeError("private-copy-detail")


class BecomesUncopyable:
    def __deepcopy__(self, memo):
        return FailingCopy()


@pytest.mark.asyncio
async def test_failed_batch_deepcopy_does_not_publish_prior_events():
    store = InMemoryEventStore()
    await store.append("existing", [Event(data={"v": 1})])
    with pytest.raises(EventStoreError, match="prepare"):
        await store.append("s", [Event(), Event(data=FailingCopy())])
    assert await store.get_stream_version("s") == 0
    assert store.get_global_position() == 1
    assert (await store.read("existing"))[0].data == {"v": 1}
    assert [item.sequence_number async for item in store.stream_all()] == [1]


@pytest.mark.asyncio
async def test_read_copy_failure_preserves_stored_version_and_is_redacted():
    store = InMemoryEventStore()
    await store.append("s", [Event(data=BecomesUncopyable())])
    for operation in (
        store.read("s"),
        anext(store.stream_all()),
        anext(store.stream_by_type(["Event"])),
    ):
        with pytest.raises(EventStoreError, match="snapshot") as caught:
            await operation
        assert "private-copy-detail" not in repr(caught.value)
        assert caught.value.__context__ is None
    assert await store.get_stream_version("s") == 1
    assert store.get_global_position() == 1


@pytest.mark.parametrize("limit", [-1, True, 1.5, "2", None])
def test_invalid_stream_capacity_fails_early(limit):
    with pytest.raises(ValueError, match="max_events_per_stream"):
        InMemoryEventStore(max_events_per_stream=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partition", "total"),
    [(0, None), (None, 2), (-1, 2), (2, 2), (0, 0), (True, 2), (0, True)],
)
async def test_invalid_partition_never_silently_streams_all(partition, total):
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    with pytest.raises(ValueError, match="invalid stream partition"):
        _ = [
            event
            async for event in store.stream_all(
                partition=partition, total_partitions=total
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [0, -1, True, 1.5])
async def test_invalid_batch_size_fails_even_for_memory_store(batch_size):
    store = InMemoryEventStore()
    with pytest.raises(ValueError, match="batch_size"):
        _ = [event async for event in store.stream_all(batch_size=batch_size)]


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [True, 1.5, "1", None])
async def test_invalid_cursor_fails_for_both_memory_stream_operations(position):
    store = InMemoryEventStore()
    with pytest.raises(ValueError, match="from_position"):
        _ = [event async for event in store.stream_all(from_position=position)]
    with pytest.raises(ValueError, match="from_position"):
        _ = [event async for event in store.stream_by_type([], from_position=position)]


@pytest.mark.asyncio
async def test_independent_subscribers_do_not_share_mutable_event_payloads():
    import asyncio

    from quadkit.events.streaming.subscriber import EventSubscriber

    store = InMemoryEventStore()
    await store.append("s", [Event(data={"items": [1]})])
    changed, seen = asyncio.Event(), asyncio.Event()
    observed = []

    async def mutating(event):
        event.data["items"].append(2)
        changed.set()

    async def observing(event):
        await changed.wait()
        observed.append(event.data["items"].copy())
        seen.set()

    subscriber = EventSubscriber(event_store=store)
    await subscriber.subscribe("mutating", mutating)
    await subscriber.subscribe("observing", observing)
    await subscriber.start()
    try:
        await asyncio.wait_for(seen.wait(), 2)
        assert observed == [[1]]
        assert (await store.read("s"))[0].data == {"items": [1]}
    finally:
        await subscriber.stop()
