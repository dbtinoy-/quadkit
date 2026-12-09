"""Polling subscriptions reject unsafe cursors and capture positions before yield."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores._stream import EventStreamMixin
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.stores.outbox import OutboxEventStore
from quadkit.events.stores.streaming import StreamingEventStore


class Pages(EventStreamMixin):
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    async def stream_all(self, from_position=0, batch_size=100, **kwargs):
        self.calls.append(("all", from_position, batch_size))
        for event in next(self.pages, []):
            yield event

    async def stream_by_type(self, event_types, from_position=0):
        self.calls.append(("type", from_position, event_types))
        for event in next(self.pages, []):
            yield event


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["direct", "outbox", "stream", "nested"])
@pytest.mark.parametrize("event_types", [None, ["DomainEvent"]])
async def test_postgres_polling_refused_before_query(wrapper, event_types):
    provider = MagicMock()
    store = PostgresEventStore(PostgresEventStoreConfig(), provider)
    if wrapper in ("outbox", "nested"):
        store = OutboxEventStore(store)
    if wrapper in ("stream", "nested"):
        store = StreamingEventStore(store)
    iterator = store.subscribe(event_types=event_types)
    with pytest.raises(EventStoreError, match="skip late commits"):
        await anext(iterator)
    provider.assert_not_called()
    provider.execute_query.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("event_types", [None, ["DomainEvent"]])
async def test_polling_captures_position_before_consumer_mutation(event_types):
    first = SimpleNamespace(sequence_number=1)
    second = SimpleNamespace(sequence_number=2)
    store = Pages([[first], [second]])
    iterator = store.subscribe(batch_size=1, event_types=event_types)
    try:
        assert await anext(iterator) is first
        first.sequence_number = 999
        assert await anext(iterator) is second
        assert [call[1] for call in store.calls] == [0, 1]
    finally:
        await iterator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [None, 0, -1, True, 1.5, "1"])
async def test_invalid_cursor_rejected_before_event_is_yielded(position):
    store = Pages([[SimpleNamespace(sequence_number=position)]])
    iterator = store.subscribe()
    with pytest.raises(EventStoreError, match="invalid stream position"):
        await anext(iterator)


@pytest.mark.asyncio
@pytest.mark.parametrize("positions", [[1, 1], [2, 1]])
async def test_nonadvancing_cursor_rejected_after_earlier_yield(positions):
    store = Pages([[SimpleNamespace(sequence_number=p) for p in positions]])
    iterator = store.subscribe()
    assert (await anext(iterator)).sequence_number == positions[0]
    with pytest.raises(EventStoreError, match="invalid stream position"):
        await anext(iterator)


@pytest.mark.asyncio
async def test_global_sequence_fallback_when_sequence_number_is_absent():
    store = Pages([[SimpleNamespace(global_sequence=4)]])
    iterator = store.subscribe()
    try:
        assert (await anext(iterator)).global_sequence == 4
    finally:
        await iterator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"from_position": True}, "from_position"),
        ({"batch_size": 0}, "batch_size"),
        ({"batch_size": True}, "batch_size"),
        ({"allow_unsafe_sequence_cursors": 1}, "allow_unsafe_sequence_cursors"),
    ],
)
async def test_bad_arguments_rejected_before_access(kwargs, match):
    store = Pages([])
    with pytest.raises(ValueError, match=match):
        await anext(store.subscribe(**kwargs))
    assert store.calls == []


@pytest.mark.asyncio
async def test_memory_store_polling_and_cancellation():
    store = InMemoryEventStore()
    await store.append("stream", [DomainEvent(), DomainEvent()])
    iterator = store.subscribe(batch_size=1)
    assert (await anext(iterator)).sequence_number == 1
    assert (await anext(iterator)).sequence_number == 2
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(iterator), 0.05)
