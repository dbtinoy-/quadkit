"""Reject known unsafe PostgreSQL cursors before subscriber side effects."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.stores.outbox import OutboxEventStore
from quadkit.events.stores.streaming import StreamingEventStore
from quadkit.events.streaming.subscriber import EventSubscriber, SubscriptionState


def postgres():
    return PostgresEventStore(PostgresEventStoreConfig(), MagicMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["direct", "outbox", "stream", "nested"])
async def test_default_refuses_known_unsafe_store_before_checkpoint_or_handler(wrapper):
    store = postgres()
    if wrapper in ("outbox", "nested"):
        store = OutboxEventStore(store)
    if wrapper in ("stream", "nested"):
        store = StreamingEventStore(store)
    checkpoint = MagicMock()
    checkpoint.get_checkpoint = AsyncMock(return_value=7)
    checkpoint.save_checkpoint = AsyncMock()
    handler = AsyncMock()
    subscriber = EventSubscriber(event_store=store, checkpoint_store=checkpoint)
    with pytest.raises(EventStoreError, match="skip late commits"):
        await subscriber.subscribe("name", handler, group_id="g", partition=0)
    checkpoint.get_checkpoint.assert_not_awaited()
    checkpoint.save_checkpoint.assert_not_awaited()
    handler.assert_not_awaited()
    assert subscriber.get_subscriptions() == []
    with pytest.raises(EventStoreError, match="skip late commits"):
        await subscriber.start()
    assert not subscriber._running
    assert not subscriber._tasks


@pytest.mark.asyncio
async def test_default_refuses_after_store_changes_before_start_events_or_resume():
    subscriber = EventSubscriber(event_store=InMemoryEventStore())
    handler = AsyncMock()
    sub = await subscriber.subscribe("name", handler)
    subscriber._event_store = postgres()
    with pytest.raises(EventStoreError, match="skip late commits"):
        await subscriber.start()
    with pytest.raises(EventStoreError, match="skip late commits"):
        await anext(subscriber.events(sub.id))
    sub.state = SubscriptionState.PAUSED
    with pytest.raises(EventStoreError, match="skip late commits"):
        await subscriber.resume(sub.id)
    assert sub.state is SubscriptionState.PAUSED
    assert sub.position == 0
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_unsafe_opt_in_permits_subscription_and_checkpoint_read():
    checkpoint = MagicMock()
    checkpoint.get_checkpoint = AsyncMock(return_value=7)
    subscriber = EventSubscriber(
        event_store=postgres(),
        checkpoint_store=checkpoint,
        allow_unsafe_sequence_cursors=True,
    )
    sub = await subscriber.subscribe("name", AsyncMock(), group_id="g", partition=0)
    assert sub.position == 7
    checkpoint.get_checkpoint.assert_awaited_once_with("sub:g:name:0")


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], object()])
def test_unsafe_opt_in_requires_exact_boolean(value):
    with pytest.raises(ValueError, match="allow_unsafe_sequence_cursors"):
        EventSubscriber(allow_unsafe_sequence_cursors=value)
