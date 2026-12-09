"""Catch-up replay safety, cleanup, filtering and reactive ownership."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.reactive import from_bus, from_store
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.stores.outbox import OutboxEventStore
from quadkit.events.stores.redis import RedisEventStore
from quadkit.events.stores.streaming import StreamingEventStore
from quadkit.events.streaming.dispatcher import StreamDispatcher


def unsafe(kind):
    pg = PostgresEventStore(PostgresEventStoreConfig(), MagicMock())
    return {
        "postgres": pg,
        "redis": RedisEventStore(MagicMock()),
        "outbox": OutboxEventStore(pg),
        "stream": StreamingEventStore(pg),
        "nested": StreamingEventStore(OutboxEventStore(pg)),
    }[kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["postgres", "redis", "outbox", "stream", "nested"])
async def test_known_unsafe_sources_fail_before_subscribe_and_reactive_start(kind):
    store = unsafe(kind)
    dispatcher = StreamDispatcher()
    handler = AsyncMock()
    with pytest.raises(EventStoreError, match="skip events"):
        await dispatcher.subscribe_catchup(handler, store)
    with pytest.raises(EventStoreError, match="skip events"):
        from_bus(dispatcher, store)
    with pytest.raises(EventStoreError, match="skip events"):
        from_store(store)
    assert dispatcher.stats.active_subscribers == 0
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_opt_in_allows_marked_source_but_does_not_guarantee_delivery():
    class UnsafeMemory(InMemoryEventStore):
        sequence_cursor_commit_ordered = False

    store = UnsafeMemory()
    await store.append("a", [Event(event_type="A")])
    dispatcher = StreamDispatcher()
    handler = AsyncMock()
    sub_id = await dispatcher.subscribe_catchup(
        handler, store, allow_unsafe_sequence_cursors=True
    )
    assert handler.await_count == 1
    assert dispatcher.unsubscribe(sub_id)
    assert (
        len([e async for e in from_store(store, allow_unsafe_sequence_cursors=True)])
        == 1
    )
    iterator = from_bus(
        dispatcher, store, allow_unsafe_sequence_cursors=True
    ).__aiter__()
    assert (await asyncio.wait_for(anext(iterator), 1)).event_type == "A"
    await iterator.aclose()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("store private"), asyncio.CancelledError()])
async def test_replay_failure_or_cancellation_removes_only_new_subscription(error):
    dispatcher = StreamDispatcher()
    handler = AsyncMock()
    prior = dispatcher.subscribe_all(handler)

    class Failing:
        async def stream_all(self, **kwargs):
            yield Event(event_type="first")
            raise error

    with pytest.raises(type(error)):
        await dispatcher.subscribe_catchup(handler, Failing())
    assert handler.await_count == 1
    assert dispatcher.stats.active_subscribers == 1
    assert prior in dispatcher._subscriptions
    assert await dispatcher.publish(Event(event_type="live")) == 1
    assert dispatcher.unsubscribe(prior)


@pytest.mark.asyncio
async def test_handler_failure_cleans_up_and_preserves_exception():
    store = InMemoryEventStore()
    await store.append("a", [Event()])
    handler = AsyncMock(side_effect=LookupError("private"))
    dispatcher = StreamDispatcher()
    with pytest.raises(LookupError, match="private"):
        await dispatcher.subscribe_catchup(handler, store)
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_type_filter_applies_to_live_as_well_as_replay_and_copies_config():
    store = InMemoryEventStore()
    await store.append("a", [Event(event_type="A"), Event(event_type="B")])
    dispatcher = StreamDispatcher()
    seen = []
    names = ["A"]
    sub = await dispatcher.subscribe_catchup(
        lambda event: seen.append(event.event_type), store, event_types=names
    )
    names[:] = ["B"]
    await dispatcher.publish(Event(event_type="A"))
    await dispatcher.publish(Event(event_type="B"))
    assert seen == ["A", "A"]
    assert dispatcher.unsubscribe(sub)


@pytest.mark.asyncio
async def test_handler_future_is_awaited_for_replay_and_live():
    store = InMemoryEventStore()
    await store.append("a", [Event()])
    dispatcher = StreamDispatcher()
    futures = []

    def handler(event):
        future = asyncio.get_running_loop().create_future()
        futures.append(future)
        return future

    task = asyncio.create_task(dispatcher.subscribe_catchup(handler, store))
    await asyncio.sleep(0)
    assert len(futures) == 1
    assert not task.done()
    futures[0].set_result(None)
    sub = await task
    live = asyncio.create_task(dispatcher.publish(Event()))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(futures) == 2
    assert not live.done()
    futures[1].set_result(None)
    assert await live == 1
    assert dispatcher.unsubscribe(sub)


@pytest.mark.asyncio
async def test_real_memory_replay_and_live_can_overlap_and_duplicate():
    store = InMemoryEventStore()
    await store.append("a", [Event(event_type="A")])
    dispatcher = StreamDispatcher()
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def handler(event):
        seen.append(event.sequence_number)
        if len(seen) == 1:
            entered.set()
            await release.wait()

    task = asyncio.create_task(dispatcher.subscribe_catchup(handler, store))
    await asyncio.wait_for(entered.wait(), 1)
    await dispatcher.publish(Event(event_type="A", sequence_number=1))
    release.set()
    sub = await task
    assert seen == [1, 1]
    assert dispatcher.unsubscribe(sub)


@pytest.mark.asyncio
async def test_reactive_replay_is_not_lost_even_if_startup_produces_many_events():
    store = InMemoryEventStore()
    await store.append("a", [Event(event_type="A", data=i) for i in range(400)])
    dispatcher = StreamDispatcher()
    iterator = from_bus(dispatcher, store).__aiter__()
    try:
        values = [await asyncio.wait_for(anext(iterator), 2) for _ in range(400)]
        assert [v.data for v in values] == list(range(400))
    finally:
        await iterator.aclose()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("private"), asyncio.CancelledError()])
async def test_reactive_replay_failure_surfaces_after_prefix_and_cleans_up(error):
    class Broken:
        async def stream_all(self, **kwargs):
            yield Event(event_type="first")
            raise error

    dispatcher = StreamDispatcher()
    iterator = from_bus(dispatcher, Broken()).__aiter__()
    assert (await asyncio.wait_for(anext(iterator), 1)).event_type == "first"
    with pytest.raises(type(error)):
        await asyncio.wait_for(anext(iterator), 1)
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_reactive_cancel_during_replay_closes_source_and_unsubscribes():
    entered, finalized = asyncio.Event(), asyncio.Event()

    class Blocking:
        async def stream_all(self, **kwargs):
            try:
                entered.set()
                await asyncio.Event().wait()
                yield Event()
            finally:
                finalized.set()

    dispatcher = StreamDispatcher()
    iterator = from_bus(dispatcher, Blocking()).__aiter__()
    task = asyncio.create_task(anext(iterator))
    await asyncio.wait_for(entered.wait(), 1)
    assert dispatcher.stats.active_subscribers == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finalized.is_set()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_reactive_cold_rechecks_marker_when_iteration_begins():
    store = InMemoryEventStore()
    stream = from_store(store)
    store.sequence_cursor_commit_ordered = False
    with pytest.raises(EventStoreError, match="skip events"):
        await anext(stream.__aiter__())


@pytest.mark.parametrize("bad", [None, 0, 1, "true", []])
def test_reactive_opt_in_requires_exact_boolean(bad):
    with pytest.raises(ValueError, match="allow_unsafe_sequence_cursors"):
        from_store(InMemoryEventStore(), allow_unsafe_sequence_cursors=bad)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("position", "types"), [(-1, None), (True, None), (0, "A"), (0, [""]), (0, [1])]
)
async def test_invalid_arguments_fail_before_register(position, types):
    dispatcher = StreamDispatcher()
    with pytest.raises(ValueError, match=r"from_position|event_types"):
        await dispatcher.subscribe_catchup(
            AsyncMock(), InMemoryEventStore(), from_position=position, event_types=types
        )
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_handler_failure_closes_replay_iterator_before_returning():
    closed = asyncio.Event()

    class Source:
        async def stream_all(self, **kwargs):
            try:
                yield Event()
                yield Event()
            finally:
                closed.set()

    dispatcher = StreamDispatcher()
    with pytest.raises(LookupError, match="handler failed"):
        await dispatcher.subscribe_catchup(
            AsyncMock(side_effect=LookupError("handler failed")), Source()
        )
    assert closed.is_set()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_reactive_live_filter_and_early_close():
    store = InMemoryEventStore()
    await store.append("a", [Event(event_type="A"), Event(event_type="B")])
    dispatcher = StreamDispatcher()
    names = ["A"]
    iterator = from_bus(dispatcher, store, event_types=names).__aiter__()
    names[:] = ["B"]
    assert (await asyncio.wait_for(anext(iterator), 1)).event_type == "A"
    await dispatcher.publish(Event(event_type="B"))
    await dispatcher.publish(Event(event_type="A"))
    assert (await asyncio.wait_for(anext(iterator), 1)).event_type == "A"
    await iterator.aclose()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_reactive_stream_does_not_subscribe_until_first_iteration():
    dispatcher = StreamDispatcher()
    stream = from_bus(dispatcher, InMemoryEventStore())
    await asyncio.sleep(0)
    assert dispatcher.stats.active_subscribers == 0
    await stream.__aiter__().aclose()
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_reactive_catchup_checks_marker_again_at_start():
    store = InMemoryEventStore()
    dispatcher = StreamDispatcher()
    stream = from_bus(dispatcher, store)
    store.sequence_cursor_commit_ordered = False
    with pytest.raises(EventStoreError, match="skip events"):
        await asyncio.wait_for(anext(stream.__aiter__()), 1)
    assert dispatcher.stats.active_subscribers == 0


@pytest.mark.asyncio
async def test_cold_replay_explicit_close_closes_source():
    closed = asyncio.Event()

    class Source:
        async def stream_all(self, **kwargs):
            try:
                yield Event()
                yield Event()
            finally:
                closed.set()

    iterator = from_store(Source()).__aiter__()
    await anext(iterator)
    await iterator.aclose()
    assert closed.is_set()
