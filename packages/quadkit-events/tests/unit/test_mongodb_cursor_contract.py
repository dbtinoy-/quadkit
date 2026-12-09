"""MongoDB cursor guards and simulated allocation/insert inversion."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.nosql.nosql import BulkWriteResult, DocumentResult
from quadkit.events.config import EventsConfig, MongoDBEventStoreConfig
from quadkit.events.exceptions import EventStoreError, ProjectionRebuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.manager import ProjectionManager
from quadkit.events.reactive import from_bus, from_store
from quadkit.events.stores.outbox import OutboxEventStore
from quadkit.events.stores.registry import EventStoreRegistry
from quadkit.events.stores.streaming import StreamingEventStore
from quadkit.events.streaming.dispatcher import StreamDispatcher
from quadkit.events.streaming.subscriber import EventSubscriber


class Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class FakeCollections:
    def __init__(self):
        self.rows = []
        self.counter = 0
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = 0

    def is_connected(self):
        return True

    def collection(self, name):
        return self

    def session(self):
        return Session()

    async def create_index(self, *args, **kwargs):
        return "index"

    async def find_one_and_update(self, *args, **kwargs):
        self.counter += 1
        return {"value": self.counter}

    async def find_one(self, *args, **kwargs):
        return None

    async def find(self, query, *, sort=None, limit=0):
        rows = list(self.rows)
        if "stream_id" in query:
            rows = [r for r in rows if r["stream_id"] == query["stream_id"]]
        if "global_sequence" in query:
            rows = [
                r
                for r in rows
                if r["global_sequence"] > query["global_sequence"]["$gt"]
            ]
        if "event_type" in query:
            rows = [r for r in rows if r["event_type"] in query["event_type"]["$in"]]
        if sort:
            key, direction = sort[0]
            rows.sort(key=lambda r: r[key], reverse=direction < 0)
        if limit:
            rows = rows[:limit]

        async def iterator():
            try:
                for row in rows:
                    yield row
            finally:
                self.closed += 1

        return iterator()

    async def insert_many(self, documents):
        if documents[0]["global_sequence"] == 1:
            self.blocked.set()
            await self.release.wait()
        self.rows.extend(documents)
        return BulkWriteResult(inserted_count=len(documents))


async def build():
    database = FakeCollections()
    config = EventsConfig(
        mongodb=MongoDBEventStoreConfig(connection_string="mongodb://test")
    )
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=database)
    store = await EventStoreRegistry.with_defaults().create("mongodb", config, resolver)
    await store.connect()
    return database, store


@pytest.mark.asyncio
async def test_cursor_guards_apply_before_io_including_wrappers():
    db, store = await build()
    for candidate in (store, OutboxEventStore(store), StreamingEventStore(store)):
        assert candidate.sequence_cursor_commit_ordered is False
        with pytest.raises(EventStoreError, match="skip"):
            from_store(candidate)
        with pytest.raises(EventStoreError, match="skip"):
            from_bus(StreamDispatcher(), candidate)
        with pytest.raises(EventStoreError, match="skip"):
            await StreamDispatcher().subscribe_catchup(AsyncMock(), candidate)
        with pytest.raises(EventStoreError, match="skip"):
            await anext(candidate.subscribe())
        with pytest.raises(EventStoreError, match="skip"):
            await EventSubscriber(candidate).subscribe("test", AsyncMock())
        manager = ProjectionManager(candidate)
        with pytest.raises(ProjectionRebuildError, match="skip"):
            await manager.rebuild_all()
    assert db.counter == 0
    assert not db.rows


@pytest.mark.asyncio
async def test_delayed_insert_can_be_skipped_despite_lossy_opt_in():
    db, store = await build()
    first = asyncio.create_task(store.append("first", [Event(event_type="one")]))
    try:
        await asyncio.wait_for(db.blocked.wait(), 2)
        await store.append("second", [Event(event_type="two")])
        visible = [
            e async for e in from_store(store, allow_unsafe_sequence_cursors=True)
        ]
        assert [e.sequence_number for e in visible] == [2]
        db.release.set()
        await first
        assert [
            e.sequence_number async for e in store.stream_all(from_position=2)
        ] == []
        assert [e.sequence_number async for e in store.stream_all()] == [1, 2]
        assert [e.sequence_number async for e in store.stream_by_type(["Event"])] == [
            1,
            2,
        ]
    finally:
        db.release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_cursor_validation_and_close():
    db, store = await build()
    db.release.set()
    await store.append("stream", [Event(), Event()])
    before = db.closed
    iterator = store.stream_all()
    assert (await anext(iterator)).sequence_number == 1
    await iterator.aclose()
    assert db.closed == before + 1
    db.rows[1]["global_sequence"] = 1
    iterator = store.stream_all()
    assert (await anext(iterator)).sequence_number == 1
    with pytest.raises(EventStoreError, match="position"):
        await anext(iterator)
    with pytest.raises(ValueError, match="partition"):
        await anext(store.stream_all(partition=0, total_partitions=1))
    with pytest.raises(ValueError, match="batch_size"):
        await anext(store.stream_all(batch_size=True))
    with pytest.raises(ValueError, match="from_position"):
        await anext(store.stream_by_type([], from_position=True))


def test_default_mongodb_payload_roundtrip_and_corrupt_identity():
    from datetime import UTC, datetime
    from uuid import uuid4

    from quadkit.events.stores.mongodb.utils import deserialize_event, serialize_event

    original = Event(
        aggregate_id=uuid4(),
        causation_id=uuid4(),
        occurred_at=datetime(2025, 1, 2, tzinfo=UTC),
        payload={"nested": ["x", 3]},
    )
    payload = serialize_event(original)
    assert payload["event_id"] == str(original.event_id)
    assert payload["aggregate_id"] == str(original.aggregate_id)
    doc = {
        "event_id": str(original.event_id),
        "event_type": "Event",
        "event_data": payload,
    }
    restored = deserialize_event(doc)
    assert restored.event_id == original.event_id
    assert restored.aggregate_id == original.aggregate_id
    assert restored.causation_id == original.causation_id
    assert restored.occurred_at == original.occurred_at
    assert restored.payload == original.payload
    payload["event_id"] = str(uuid4())
    with pytest.raises(EventStoreError, match="restore"):
        deserialize_event(doc)
    del payload["event_id"]
    assert deserialize_event(doc).event_id == original.event_id


def test_mongodb_custom_serializers_are_still_delegated():
    from quadkit.events.stores.mongodb.utils import deserialize_event, serialize_event

    event = Event()
    serializer = MagicMock()
    serializer.serialize.return_value = {"custom": 3}
    serializer.deserialize.return_value = event
    assert serialize_event(event, serializer) == {"custom": 3}
    doc = {"event_type": "Example", "event_data": {"custom": 3}}
    assert deserialize_event(doc, serializer) is event
    serializer.deserialize.assert_called_once_with("Example", {"custom": 3})


@pytest.mark.asyncio
async def test_migration_and_verification_reject_mongodb_cursor():
    from quadkit.events.stores.memory import InMemoryEventStore
    from quadkit.events.stores.migration import migrate_store, verify_migration

    _, store = await build()
    memory = InMemoryEventStore()
    for source, target in ((store, memory), (memory, store)):
        with pytest.raises(ValueError, match="unsafe"):
            await migrate_store(source, target)
        valid, errors = await verify_migration(source, target)
        assert not valid
        assert errors == ["Known unsafe global event cursor cannot be verified"]


def test_mongodb_payload_invalid_encoding_fails_without_disclosing_details():
    from quadkit.events.stores.mongodb.utils import serialize_event

    class Private:
        pass

    with pytest.raises(EventStoreError, match="encode") as exc:
        serialize_event(Event(value=Private()))
    assert "Private" not in str(exc.value)


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), 2**63, {1: "x"}, {"nul\x00key": 1}, (1, 2)]
)
def test_default_mongodb_payload_rejects_unrepresentable_values(value):
    from quadkit.events.stores.mongodb.utils import serialize_event

    with pytest.raises(EventStoreError, match="encode"):
        serialize_event(Event(payload=value))


@pytest.mark.asyncio
async def test_invalid_default_payload_does_not_insert_any_events():
    db, store = await build()
    with pytest.raises(EventStoreError, match="encode"):
        await store.append("s", [Event(), Event(payload=object())])
    assert not db.rows
    # Sequence allocation precedes encoding and is not rolled back.
    assert db.counter == 2


def test_default_mongodb_payload_rejects_cycles():
    from quadkit.events.stores.mongodb.utils import serialize_event

    cycle = []
    cycle.append(cycle)
    with pytest.raises(EventStoreError, match="encode"):
        serialize_event(Event(payload=cycle))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result", [None, {}, {"value": True}, {"value": "1"}, {"value": 0}, {"value": -1}]
)
async def test_invalid_counter_response_fails_before_insertion(result):
    db, store = await build()
    db.find_one_and_update = AsyncMock(return_value=result)
    with pytest.raises(EventStoreError, match="sequence acknowledgement"):
        await store.append("s", [Event()])
    assert not db.rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        True,
        {"inserted_count": 1},
        BulkWriteResult(inserted_count=0),
        BulkWriteResult(inserted_count=True),
        BulkWriteResult(inserted_count=2),
    ],
)
async def test_invalid_insert_ack_reports_unknown_outcome(result):
    db, store = await build()

    async def insert(documents):
        db.rows.extend(documents)
        return result

    db.insert_many = insert
    with pytest.raises(EventStoreError, match="insert acknowledgement"):
        await store.append("s", [Event()])
    # A malformed response does not roll back a write that already happened.
    assert len(db.rows) == 1
    assert await store.get_stream_version("s") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        None,
        {},
        {"stream_id": "s", "stream_version": True},
        {"stream_id": "s", "stream_version": "2"},
        {"stream_id": "s", "stream_version": 0},
        {"stream_id": "wrong", "stream_version": 1},
    ],
)
async def test_invalid_version_results_fail_closed(row):
    db, store = await build()
    closed = asyncio.Event()

    async def items():
        try:
            yield row
        finally:
            closed.set()

    db.find = AsyncMock(return_value=items())
    with pytest.raises(EventStoreError, match="stream version"):
        await store.append("s", [Event()])
    assert closed.is_set()
    assert db.counter == 0
    assert not db.rows


@pytest.mark.asyncio
async def test_duplicate_version_rows_rejected():
    db, store = await build()

    async def items():
        yield {"stream_id": "s", "stream_version": 2}
        yield {"stream_id": "s", "stream_version": 1}

    db.find = AsyncMock(return_value=items())
    with pytest.raises(EventStoreError, match="stream version"):
        await store.get_stream_version("s")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        True,
        {"matched_count": 1},
        DocumentResult(acknowledged=False, matched_count=1),
        DocumentResult(matched_count=True),
        DocumentResult(matched_count=-1),
    ],
)
async def test_delete_requires_valid_acknowledgement(result):
    db, store = await build()
    db.delete_many = AsyncMock(return_value=result)
    with pytest.raises(EventStoreError, match="delete acknowledgement"):
        await store.delete_stream("s")
    with pytest.raises(EventStoreError, match="delete acknowledgement"):
        await store.compact("s", 1)


@pytest.mark.asyncio
async def test_deletions_and_versions_validate_before_io():
    db, store = await build()
    db.delete_many = AsyncMock(return_value=DocumentResult(matched_count=2))
    with pytest.raises(ValueError, match="stream_id"):
        await store.delete_stream("")
    with pytest.raises(ValueError, match="up_to_version"):
        await store.compact("s", True)
    with pytest.raises(ValueError, match="expected_version"):
        await store.append("s", [Event()], expected_version=True)
    db.delete_many.assert_not_awaited()
    assert await store.delete_stream("s") == 2
    assert await store.compact("s", 0) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, True, "", 3])
async def test_failed_index_ack_leaves_store_disconnected_and_allows_retry(result):
    db, store = await build()
    db.create_index = AsyncMock(return_value=result)
    with pytest.raises(EventStoreError, match="index acknowledgement"):
        await store.connect()
    assert not store._connected
    with pytest.raises(RuntimeError, match="not connected"):
        _ = store.events
    db.create_index = AsyncMock(return_value="index")
    await store.connect()
    assert store._connected
    assert db.create_index.await_count == 4


@pytest.mark.asyncio
async def test_cancellation_after_insert_is_an_unknown_outcome():
    db, store = await build()
    inserted = asyncio.Event()

    async def insert(documents):
        db.rows.extend(documents)
        inserted.set()
        await asyncio.Event().wait()

    db.insert_many = insert
    task = asyncio.create_task(store.append("s", [Event()]))
    await asyncio.wait_for(inserted.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.get_stream_version("s") == 1


@pytest.mark.asyncio
async def test_cancelled_index_creation_does_not_expose_store_collections():
    db, store = await build()
    entered = asyncio.Event()

    async def create(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    db.create_index = create
    task = asyncio.create_task(store.connect())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not store._connected
    with pytest.raises(RuntimeError, match="not connected"):
        _ = store.events


@pytest.mark.asyncio
async def test_bson_int64_positions_and_versions_normalize_to_builtin_int():
    bson = pytest.importorskip("bson.int64")
    db, store = await build()
    db.release.set()
    db.counter = 2**31
    await store.append("s", [Event()])
    db.rows[0]["global_sequence"] = bson.Int64(2**31 + 1)
    db.rows[0]["stream_version"] = bson.Int64(2**31 + 2)
    version = await store.get_stream_version("s")
    assert type(version) is int
    assert version == 2**31 + 2
    events = [e async for e in store.stream_all()]
    assert type(events[0].sequence_number) is int
    assert events[0].sequence_number == 2**31 + 1
    db.find_one_and_update = AsyncMock(return_value={"value": bson.Int64(2**31 + 3)})
    position = await store._get_next_sequence()
    assert type(position) is int
    assert position == 2**31 + 3
