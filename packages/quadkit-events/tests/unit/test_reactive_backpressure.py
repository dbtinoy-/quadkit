"""Bounded reactive bridge backpressure, failure and cleanup."""

import asyncio

import pytest

from quadkit.events.messages.event import Event
from quadkit.events.reactive import from_bus
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.streaming.dispatcher import StreamDispatcher


@pytest.mark.parametrize("capacity", [0, -1, True, 1.5, "1", None])
def test_invalid_capacity_rejected(capacity):
    with pytest.raises(ValueError, match="positive integer"):
        from_bus(StreamDispatcher(), InMemoryEventStore(), buffer_capacity=capacity)


@pytest.mark.asyncio
async def test_replay_backpressure_and_close_unblocks_publishers():
    reached, closed = asyncio.Event(), asyncio.Event()

    class Source:
        async def stream_all(self, **kwargs):
            try:
                for i in range(3):
                    if i == 2:
                        reached.set()
                    yield Event(data=i)
            finally:
                closed.set()

    dispatcher = StreamDispatcher()
    stream = from_bus(dispatcher, Source(), buffer_capacity=1).__aiter__()
    assert (await anext(stream)).data == 0
    await asyncio.wait_for(reached.wait(), 1)
    # The replay has one buffered event and is blocked enqueuing the third.
    live = asyncio.create_task(dispatcher.publish(Event(data="live")))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not live.done()
    await asyncio.wait_for(stream.aclose(), 1)
    await asyncio.wait_for(live, 1)
    assert closed.is_set()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_error_after_full_buffer_does_not_deadlock():
    failed = asyncio.Event()

    class Source:
        async def stream_all(self, **kwargs):
            yield Event(data=1)
            yield Event(data=2)
            failed.set()
            raise LookupError("replay failed")

    dispatcher = StreamDispatcher()
    stream = from_bus(dispatcher, Source(), buffer_capacity=1).__aiter__()
    assert (await anext(stream)).data == 1
    await asyncio.wait_for(failed.wait(), 1)
    assert (await anext(stream)).data == 2
    with pytest.raises(LookupError, match="replay failed"):
        await asyncio.wait_for(anext(stream), 1)
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_live_publisher_resumes_when_space_is_available():
    store = InMemoryEventStore()
    await store.append("a", [Event(data="start")])
    dispatcher = StreamDispatcher()
    stream = from_bus(dispatcher, store, buffer_capacity=1).__aiter__()
    assert (await anext(stream)).data == "start"
    assert await dispatcher.publish(Event(data=1)) == 1
    blocked = asyncio.create_task(dispatcher.publish(Event(data=2)))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not blocked.done()
    assert (await anext(stream)).data == 1
    assert await asyncio.wait_for(blocked, 1) == 1
    assert (await anext(stream)).data == 2
    await stream.aclose()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_cancel_blocked_publisher_preserves_buffer():
    store = InMemoryEventStore()
    await store.append("a", [Event(data="start")])
    dispatcher = StreamDispatcher()
    stream = from_bus(dispatcher, store, buffer_capacity=1).__aiter__()
    assert (await anext(stream)).data == "start"
    assert await dispatcher.publish(Event(data=1)) == 1
    blocked = asyncio.create_task(dispatcher.publish(Event(data=2)))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not blocked.done()
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked
    assert (await anext(stream)).data == 1
    assert await dispatcher.publish(Event(data=3)) == 1
    assert (await anext(stream)).data == 3
    await stream.aclose()
    assert dispatcher.stats.active_subscribers == 0
