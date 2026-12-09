"""Direct subscriber iterators validate cursors and avoid local consumer overlap."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.checkpoints import InMemoryCheckpointStore
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.streaming.subscriber import EventSubscriber, SubscriptionState


class Selected(Event):
    pass


class Other(Event):
    pass


class Store:
    def __init__(self, events):
        self.items = events
        self.calls = 0
        self.closed = False

    async def stream_all(self, **kwargs):
        self.calls += 1
        try:
            for event in self.items:
                yield event
        finally:
            self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, True, 0, -1, 1.0, "1"])
async def test_invalid_position_is_rejected_before_yield(value):
    store = Store([SimpleNamespace(sequence_number=value)])
    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("items", AsyncMock())
    iterator = subscriber.events(sub.id)
    with pytest.raises(EventStoreError, match="invalid stream position"):
        await anext(iterator)
    assert store.closed
    assert sub.position == 0
    assert not subscriber._direct_iterators


@pytest.mark.asyncio
@pytest.mark.parametrize("positions", [[1, 1], [2, 1]])
async def test_nonadvancing_after_prior_event_is_rejected(positions):
    store = Store([Event(sequence_number=n) for n in positions])
    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("items", AsyncMock())
    iterator = subscriber.events(sub.id)
    assert (await anext(iterator)).sequence_number == positions[0]
    with pytest.raises(EventStoreError, match="invalid stream position"):
        await anext(iterator)
    assert sub.position == positions[0]
    assert store.closed


@pytest.mark.asyncio
async def test_cursor_order_is_validated_even_for_filtered_out_events():
    store = Store([Other(sequence_number=5), Selected(sequence_number=4)])
    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("items", AsyncMock(), event_types={Selected})
    with pytest.raises(EventStoreError, match="invalid stream position"):
        await anext(subscriber.events(sub.id))
    assert sub.position == 0
    assert store.closed


@pytest.mark.asyncio
async def test_manual_iterator_excludes_other_local_consumers_and_lifecycle():
    store = InMemoryEventStore()
    await store.append("s", [Event(label="a"), Event(label="b")])
    checkpoints = InMemoryCheckpointStore()
    subscriber = EventSubscriber(event_store=store, checkpoint_store=checkpoints)
    sub = await subscriber.subscribe("items", AsyncMock())
    iterator = subscriber.events(sub.id)
    try:
        first = await anext(iterator)
        assert first.label == "a"
        assert sub.position == 1
        assert await checkpoints.get_checkpoint("items") == 0
        with pytest.raises(EventStoreError, match="active consumer"):
            await anext(subscriber.events(sub.id))
        with pytest.raises(EventStoreError, match="Close the direct"):
            await subscriber.start()
        with pytest.raises(EventStoreError, match="Close the direct"):
            await subscriber.pause(sub.id)
        with pytest.raises(EventStoreError, match="Close the direct"):
            await subscriber.unsubscribe(sub.id)
        # stop only manages background tasks, not direct iterators.
        await subscriber.stop()
        assert (await anext(iterator)).label == "b"
    finally:
        await iterator.aclose()
    assert sub.position == 2
    assert not subscriber._direct_iterators
    await subscriber.start()
    await subscriber.stop()
    assert await subscriber.unsubscribe(sub.id)


@pytest.mark.asyncio
async def test_direct_iterator_cannot_overlap_running_or_stopping_worker():
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(_event):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup.set()
            await release.wait()
            raise

    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("items", handler)
    await subscriber.start()
    await asyncio.wait_for(entered.wait(), 5)
    stopping = asyncio.create_task(subscriber.stop())
    try:
        await asyncio.wait_for(cleanup.wait(), 5)
        with pytest.raises(EventStoreError, match="active consumer"):
            await anext(subscriber.events(sub.id))
        release.set()
        await asyncio.wait_for(stopping, 5)
        iterator = subscriber.events(sub.id)
        try:
            assert (await anext(iterator)).sequence_number == 1
        finally:
            await iterator.aclose()
    finally:
        release.set()
        await asyncio.gather(stopping, return_exceptions=True)
        await subscriber.stop()


@pytest.mark.asyncio
async def test_cancellation_closes_underlying_stream_and_releases_slot():
    entered, closed = asyncio.Event(), asyncio.Event()

    class Blocking:
        async def stream_all(self, **kwargs):
            try:
                entered.set()
                await asyncio.Event().wait()
                yield Event(sequence_number=1)
            finally:
                closed.set()

    subscriber = EventSubscriber(event_store=Blocking())
    sub = await subscriber.subscribe("items", AsyncMock())
    iterator = subscriber.events(sub.id)
    waiting = asyncio.create_task(anext(iterator))
    await asyncio.wait_for(entered.wait(), 5)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert closed.is_set()
    assert not subscriber._direct_iterators
    assert sub.position == 0
    assert await subscriber.pause(sub.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [0, -1, True, 1.5])
async def test_invalid_batch_rejected_without_query(batch):
    store = Store([Event(sequence_number=1)])
    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("items", AsyncMock())
    with pytest.raises(ValueError, match="batch_size"):
        await anext(subscriber.events(sub.id, batch_size=batch))
    assert store.calls == 0
    assert not subscriber._direct_iterators


@pytest.mark.asyncio
async def test_inactive_or_corrupt_subscription_cannot_iterate():
    store = Store([Event(sequence_number=1)])
    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("items", AsyncMock())
    sub.position = True
    with pytest.raises(EventStoreError, match="invalid stream position"):
        await anext(subscriber.events(sub.id))
    sub.position = 0
    sub.state = SubscriptionState.PAUSED
    with pytest.raises(EventStoreError, match="not active"):
        await anext(subscriber.events(sub.id))
    assert store.calls == 0


@pytest.mark.asyncio
async def test_cancelled_close_keeps_slot_until_stream_cleanup_finishes():
    cleaning, release = asyncio.Event(), asyncio.Event()

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return Event(sequence_number=1)

        async def aclose(self):
            cleaning.set()
            await release.wait()

    class BlockingClose:
        def stream_all(self, **kwargs):
            return Stream()

    subscriber = EventSubscriber(event_store=BlockingClose())
    sub = await subscriber.subscribe("items", AsyncMock())
    iterator = subscriber.events(sub.id)
    assert (await anext(iterator)).sequence_number == 1
    closing = asyncio.create_task(iterator.aclose())
    try:
        await asyncio.wait_for(cleaning.wait(), 5)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        with pytest.raises(EventStoreError, match="Close the direct"):
            await subscriber.start()
        assert sub.id in subscriber._direct_iterators
        release.set()

        async def wait_for_slot():
            while sub.id in subscriber._direct_iterators:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_slot(), 5)
        await subscriber.start()
    finally:
        release.set()
        await asyncio.gather(closing, return_exceptions=True)
        await subscriber.stop()
