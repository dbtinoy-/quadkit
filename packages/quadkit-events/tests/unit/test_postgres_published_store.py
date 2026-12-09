"""Typed publication adapter validation and cursor boundaries."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.postgres.config import PostgresEventStoreConfig
from quadkit.events.stores.postgres.event_store import PostgresEventStore
from quadkit.events.stores.postgres.publication import PostgresEventPublication
from quadkit.events.stores.postgres.published_store import PostgresPublishedEventStore
from quadkit.events.stores.streaming import StreamingEventStore
from quadkit.events.streaming.subscriber import EventSubscriber


def make_store():
    source = PostgresEventStore(
        PostgresEventStoreConfig(events_table="events"), MagicMock()
    )
    publication = PostgresEventPublication(
        MagicMock(), events_table="events", feed_table="feed", counter_table="counter"
    )
    return PostgresPublishedEventStore(source, publication), source, publication


def row(position, kind="A"):
    return {
        "publication_position": position,
        "source_sequence": position,
        "stream_version": position,
        "stream_id": "s",
        "event_type": kind,
        "event_data": b"{}",
        "event_id": "01e7f8b2-9f7d-4d79-9873-836e333f40a9",
        "metadata": b"{}",
        "timestamp": None,
    }


@pytest.mark.asyncio
async def test_pages_are_decoded_before_exposing_any_event():
    store, source, publication = make_store()
    publication.read_batch = AsyncMock(return_value=[row(1), row(2)])

    def decode(record):
        if record["publication_position"] == 2:
            raise RuntimeError("private data")
        return Event()

    source._deserialize_event = decode
    iterator = store.stream_all(batch_size=2)
    with pytest.raises(
        EventStoreError, match="decode PostgreSQL publication page"
    ) as exc:
        await anext(iterator)
    assert "private" not in str(exc.value)
    assert exc.value.__suppress_context__


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["gap", "type", "version", "missing", "decoder"])
async def test_malformed_pages_fail_before_first_yield(defect):
    store, source, publication = make_store()
    rows = [row(1), row(2)]
    if defect == "gap":
        rows[1]["publication_position"] = 3
    elif defect == "type":
        rows[1]["event_type"] = None
    elif defect == "version":
        rows[1]["stream_version"] = True
    elif defect == "missing":
        del rows[1]["metadata"]
    publication.read_batch = AsyncMock(return_value=rows)
    source._deserialize_event = lambda record: (
        "not an event"
        if defect == "decoder" and record["publication_position"] == 2
        else Event()
    )
    with pytest.raises(EventStoreError, match="decode"):
        await anext(store.stream_all(batch_size=2))


@pytest.mark.asyncio
async def test_source_delegation_and_no_deletion_or_connection_ownership():
    store, source, publication = make_store()
    source.append = AsyncMock(return_value=2)
    source.read = AsyncMock(return_value=[Event()])
    source.get_stream_version = AsyncMock(return_value=2)
    assert await store.append("s", [Event()], 1) == 2
    assert len(await store.read("s", 1, 2, 1)) == 1
    assert await store.get_stream_version("s") == 2
    source.read.assert_awaited_once_with("s", 1, 2, 1)
    with pytest.raises(EventStoreError, match="Compaction is unsupported"):
        await store.compact("s", 1)
    await store.close()
    publication._connection.close.assert_not_called()


@pytest.mark.asyncio
async def test_unsupported_cursor_guard_survives_decorators():
    store, _, publication = make_store()
    publication.read_batch = AsyncMock()
    for adapter in (store, StreamingEventStore(store)):
        assert adapter.sequence_cursor_commit_ordered is False
        with pytest.raises(EventStoreError, match="cursor can skip"):
            await EventSubscriber(event_store=adapter).subscribe("test", lambda _: None)
        with pytest.raises(EventStoreError, match="cursor can skip"):
            await anext(adapter.subscribe())
    publication.read_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_partition_and_bounds_rejected_before_query():
    store, _, publication = make_store()
    publication.read_batch = AsyncMock()
    with pytest.raises(ValueError, match="Partitioned"):
        await anext(store.stream_all(partition=0, total_partitions=1))
    with pytest.raises(ValueError, match="batch_size"):
        await anext(store.stream_all(batch_size=0))
    with pytest.raises(ValueError, match="from_position"):
        await anext(store.stream_all(from_position=-1))
    with pytest.raises(ValueError, match="event_types"):
        await anext(store.stream_by_type([None]))
    with pytest.raises(ValueError, match="count"):
        await store.read_all(count=0)
    publication.read_batch.assert_not_awaited()


def test_requires_matching_source_table():
    source = PostgresEventStore(
        PostgresEventStoreConfig(events_table="other"), MagicMock()
    )
    pub = PostgresEventPublication(
        MagicMock(), events_table="events", feed_table="feed", counter_table="counter"
    )
    with pytest.raises(ValueError, match="source event table"):
        PostgresPublishedEventStore(source, pub)
    with pytest.raises(TypeError, match="PostgreSQL event store"):
        PostgresPublishedEventStore(source, MagicMock())


@pytest.mark.asyncio
async def test_paging_filter_and_snapshot_cursor_when_consumer_mutates_event():
    store, source, publication = make_store()
    pages = [[row(1, "A"), row(2, "B")], [row(3, "A")], []]
    publication.read_batch = AsyncMock(side_effect=pages)
    source._deserialize_event = lambda _: Event()
    iterator = store.stream_all(batch_size=2)
    first = await anext(iterator)
    object.__setattr__(first, "sequence_number", 999)
    assert (await anext(iterator)).sequence_number == 2
    assert (await anext(iterator)).sequence_number == 3
    with pytest.raises(StopAsyncIteration):
        await anext(iterator)
    assert [call.args[0] for call in publication.read_batch.await_args_list] == [
        0,
        2,
        3,
    ]
    publication.read_batch = AsyncMock(side_effect=[[row(1, "A"), row(2, "B")], []])
    assert [event.sequence_number async for event in store.stream_by_type(["B"])] == [2]
    publication.read_batch = AsyncMock(side_effect=[[row(2), row(3)], []])
    assert [event.sequence_number for event in await store.read_all(2, 2)] == [2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["id", "timestamp"])
async def test_invalid_event_identity_or_timestamp_rejected(defect):
    store, source, publication = make_store()
    item = row(1)
    if defect == "id":
        item["event_id"] = "private-not-a-uuid"
    publication.read_batch = AsyncMock(return_value=[item])
    bad_time = "private-not-a-time" if defect == "timestamp" else None
    source._deserialize_event = lambda _: Event(
        **({"occurred_at": bad_time} if bad_time else {})
    )
    with pytest.raises(EventStoreError, match="decode") as exc:
        await anext(store.stream_all())
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
async def test_upcasting_sees_row_metadata_and_cannot_replace_it():
    from uuid import UUID

    store, source, publication = make_store()
    publication.read_batch = AsyncMock(return_value=[row(1)])
    original = Event(version=900)
    source._deserialize_event = lambda _: original
    seen = []

    async def upcast(events):
        event = events[0]
        seen.append(
            (event.event_id, event.version, event.sequence_number, event.stream_id)
        )
        object.__setattr__(event, "event_id", UUID(int=0))
        object.__setattr__(event, "version", 500)
        object.__setattr__(event, "sequence_number", 500)
        return [event]

    source._apply_upcasting = upcast
    event = await anext(store.stream_all())
    expected_id = UUID(row(1)["event_id"])
    assert seen == [(expected_id, 1, 1, "s")]
    assert event.event_id == expected_id
    assert event.version == 1
    assert event.sequence_number == 1
    assert original.version == 900


@pytest.mark.asyncio
async def test_outbox_refuses_publication_adapter_before_any_write():
    from quadkit.events.stores.outbox import OutboxEventStore

    store, source, publication = make_store()
    source.append = AsyncMock()
    publication.read_batch = AsyncMock()
    with pytest.raises(EventStoreError, match="Outbox must wrap the source"):
        await OutboxEventStore(store).append("s", [Event()])
    source.append.assert_not_awaited()
    publication.read_batch.assert_not_awaited()
