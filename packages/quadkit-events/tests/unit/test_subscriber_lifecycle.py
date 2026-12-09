"""Subscriber lifecycle is serialized per instance on one event loop."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.checkpoints import InMemoryCheckpointStore
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.streaming.subscriber import EventSubscriber, SubscriptionState


async def wait_for(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


@pytest.mark.asyncio
async def test_concurrent_starts_create_one_consumer_per_subscription():
    store = InMemoryEventStore()
    await store.append("s", [Event(label="once")])
    started = asyncio.Event()
    handler = AsyncMock()

    async def handle(_event):
        started.set()
        await asyncio.Event().wait()

    handler.side_effect = handle
    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("name", handler)
    await asyncio.gather(*(subscriber.start() for _ in range(50)))
    try:
        await asyncio.wait_for(started.wait(), 5)
        handler.assert_awaited_once()
        assert len(subscriber._tasks) == 1
        assert sub.position == 0
    finally:
        await asyncio.gather(*(subscriber.stop() for _ in range(10)))
    assert not subscriber._tasks


@pytest.mark.asyncio
async def test_stop_waits_for_cleanup_and_cancelled_waiter_does_not_recancel():
    store = InMemoryEventStore()
    await store.append("s", [Event(label="first")])
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = 0
    received = []

    async def handler(event):
        nonlocal cancellations
        received.append(event.label)
        entered.set()
        if len(received) > 1:
            return
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            await release.wait()
            # Simulate a handler swallowing cancellation after an effect.

    checkpoints = InMemoryCheckpointStore()
    subscriber = EventSubscriber(
        event_store=store, checkpoint_store=checkpoints, checkpoint_interval=1
    )
    sub = await subscriber.subscribe("name", handler)
    await subscriber.start()
    await asyncio.wait_for(entered.wait(), 5)
    first = asyncio.create_task(subscriber.stop())
    second = None
    try:
        await asyncio.wait_for(cleaning.wait(), 5)
        second = asyncio.create_task(subscriber.stop())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(EventStoreError, match="still stopping"):
            await subscriber.start()
        assert cancellations == 1
        assert not second.done()
        release.set()
        await asyncio.wait_for(second, 5)
        assert sub.position == 0
        assert sub.events_processed == 0
        assert await checkpoints.get_checkpoint("name") == 0
        assert cancellations == 1
        await subscriber.start()
        await wait_for(lambda: sub.position == 1)
        assert received == ["first", "first"]
    finally:
        release.set()
        if second is not None:
            await asyncio.gather(second, return_exceptions=True)
        await subscriber.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["pause", "unsubscribe"])
async def test_pause_and_unsubscribe_wait_and_prevent_early_resume(operation):
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = 0

    async def handler(_event):
        nonlocal cancellations
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            await release.wait()
            raise

    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("name", handler)
    await subscriber.start()
    await asyncio.wait_for(entered.wait(), 5)
    operation_task = asyncio.create_task(getattr(subscriber, operation)(sub.id))
    try:
        await asyncio.wait_for(cleaning.wait(), 5)
        assert not operation_task.done()
        if operation == "pause":
            with pytest.raises(EventStoreError, match="still stopping"):
                await subscriber.resume(sub.id)
        else:
            assert sub.state is SubscriptionState.STOPPED
            assert not await subscriber.resume(sub.id)
        assert cancellations == 1
        release.set()
        assert await asyncio.wait_for(operation_task, 5) is True
        if operation == "pause":
            assert sub.state is SubscriptionState.PAUSED
            assert await subscriber.resume(sub.id)
        else:
            assert subscriber.get_subscription(sub.id) is None
    finally:
        release.set()
        await asyncio.gather(operation_task, return_exceptions=True)
        await subscriber.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["stop", "pause", "unsubscribe"])
async def test_handler_cannot_join_itself(method):
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    checked = asyncio.Event()
    subscriber = EventSubscriber(event_store=store)
    sub = None

    async def handler(_event):
        call = (
            subscriber.stop()
            if method == "stop"
            else getattr(subscriber, method)(sub.id)
        )
        with pytest.raises(EventStoreError, match=r"cannot .* itself"):
            await call
        checked.set()

    sub = await subscriber.subscribe("name", handler)
    await subscriber.start()
    try:
        await asyncio.wait_for(checked.wait(), 5)
        assert sub.state is SubscriptionState.ACTIVE
        assert subscriber._running
    finally:
        await subscriber.stop()


@pytest.mark.asyncio
async def test_creation_failure_cancels_partial_start_and_closes_failed_coroutine(
    monkeypatch,
):
    from quadkit.events.streaming import subscriber as module

    subscriber = EventSubscriber(event_store=InMemoryEventStore())
    await subscriber.subscribe("first", AsyncMock())
    await subscriber.subscribe("second", AsyncMock())
    original = asyncio.create_task
    created, rejected = [], []

    def create(coro):
        if created:
            rejected.append(coro)
            raise RuntimeError("creation failed")
        task = original(coro)
        created.append(task)
        return task

    monkeypatch.setattr(module.asyncio, "create_task", create)
    with pytest.raises(RuntimeError, match="creation failed"):
        await subscriber.start()
    monkeypatch.setattr(module.asyncio, "create_task", original)
    assert rejected[0].cr_frame is None
    assert not subscriber._running
    await asyncio.gather(*created, return_exceptions=True)
    await subscriber.start()
    try:
        assert len(subscriber._tasks) == 2
    finally:
        await subscriber.stop()


@pytest.mark.asyncio
async def test_repeated_start_picks_up_new_subscriptions_without_duplicating_old():
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    first, second = AsyncMock(), AsyncMock()
    subscriber = EventSubscriber(event_store=store)
    await subscriber.subscribe("first", first)
    await subscriber.start()
    try:
        await wait_for(lambda: first.await_count == 1)
        await subscriber.subscribe("second", second)
        await asyncio.gather(*(subscriber.start() for _ in range(10)))
        await wait_for(lambda: second.await_count == 1)
        assert first.await_count == 1
        assert len(subscriber._tasks) == 2
    finally:
        await subscriber.stop()


def test_subscriber_lifecycle_rejects_different_event_loop():
    subscriber = EventSubscriber(event_store=InMemoryEventStore())
    asyncio.run(subscriber.start())
    with pytest.raises(EventStoreError, match="one event loop"):
        asyncio.run(subscriber.stop())


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["pause", "unsubscribe"])
async def test_cancelled_operation_waiter_does_not_cancel_cleanup_twice(operation):
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = 0

    async def handler(_event):
        nonlocal cancellations
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            await release.wait()
            raise

    subscriber = EventSubscriber(event_store=store)
    sub = await subscriber.subscribe("name", handler)
    await subscriber.start()
    await asyncio.wait_for(entered.wait(), 5)
    first = asyncio.create_task(getattr(subscriber, operation)(sub.id))
    second = None
    try:
        await asyncio.wait_for(cleaning.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(getattr(subscriber, operation)(sub.id))
        await asyncio.sleep(0)
        assert not second.done()
        assert cancellations == 1
        release.set()
        assert await asyncio.wait_for(second, 5)
        assert cancellations == 1
    finally:
        release.set()
        if second:
            await asyncio.gather(second, return_exceptions=True)
        await subscriber.stop()


@pytest.mark.asyncio
async def test_stop_waits_for_group_lease_release():
    class Checkpoints(InMemoryCheckpointStore):
        def __init__(self):
            super().__init__()
            self.releasing, self.release = asyncio.Event(), asyncio.Event()

        async def release_lock(self, name, owner):
            self.releasing.set()
            await self.release.wait()
            await super().release_lock(name, owner)

    store = InMemoryEventStore()
    await store.append("s", [Event()])
    entered = asyncio.Event()

    async def handler(_event):
        entered.set()
        await asyncio.Event().wait()

    checkpoints = Checkpoints()
    subscriber = EventSubscriber(
        event_store=store, checkpoint_store=checkpoints, total_partitions=1
    )
    await subscriber.subscribe("name", handler, group_id="g", partition=0)
    await subscriber.start()
    await asyncio.wait_for(entered.wait(), 5)
    stopping = asyncio.create_task(subscriber.stop())
    try:
        await asyncio.wait_for(checkpoints.releasing.wait(), 5)
        assert not stopping.done()
        assert not await checkpoints.acquire_lock("sub:g:name:0", "other")
        checkpoints.release.set()
        await asyncio.wait_for(stopping, 5)
        assert await checkpoints.acquire_lock("sub:g:name:0", "other")
    finally:
        checkpoints.release.set()
        await asyncio.gather(stopping, return_exceptions=True)
        await subscriber.stop()


@pytest.mark.asyncio
async def test_resume_creation_failure_keeps_subscription_paused(monkeypatch):
    from quadkit.events.streaming import subscriber as module

    subscriber = EventSubscriber(event_store=InMemoryEventStore())
    sub = await subscriber.subscribe("name", AsyncMock())
    assert await subscriber.pause(sub.id)
    await subscriber.start()
    original = asyncio.create_task
    failed = []

    def fail(coro):
        failed.append(coro)
        raise RuntimeError("creation failed")

    try:
        monkeypatch.setattr(module.asyncio, "create_task", fail)
        with pytest.raises(RuntimeError, match="creation failed"):
            await subscriber.resume(sub.id)
        monkeypatch.setattr(module.asyncio, "create_task", original)
        assert sub.state is SubscriptionState.PAUSED
        assert failed[0].cr_frame is None
        assert await subscriber.resume(sub.id)
    finally:
        monkeypatch.setattr(module.asyncio, "create_task", original)
        await subscriber.stop()
