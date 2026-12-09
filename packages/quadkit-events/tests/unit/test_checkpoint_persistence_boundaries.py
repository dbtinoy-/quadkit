"""Checkpoint reads and writes must fail closed on malformed SQL results."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.checkpoints import (
    InMemoryCheckpointStore,
    SqlCheckpointStore,
)
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.streaming.subscriber import EventSubscriber, SubscriptionState


async def create_schema(conn):
    await conn.execute(
        "CREATE TABLE event_checkpoints (name TEXT PRIMARY KEY, position INTEGER, updated_at TEXT)"
    )
    await conn.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [None, -1, 1.5, "broken"])
async def test_sqlite_invalid_saved_position_is_not_treated_as_a_checkpoint(
    tmp_path, position
):
    async with aiosqlite.connect(tmp_path / "c.sqlite") as conn:
        await create_schema(conn)
        await conn.execute(
            "INSERT INTO event_checkpoints VALUES (?, ?, ?)", ("bad", position, "t")
        )
        await conn.commit()
        store = SqlCheckpointStore(conn)
        assert await store.get_checkpoint("missing") == 0
        with pytest.raises(EventStoreError, match="non-negative integer"):
            await store.get_checkpoint("bad")
        with pytest.raises(EventStoreError, match="non-negative integer"):
            await store.list_checkpoints()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["insert", "update"])
async def test_sqlite_suppressed_write_raises_and_preserves_checkpoint(
    tmp_path, operation
):
    path = tmp_path / "c.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as reader:
        await create_schema(conn)
        store = SqlCheckpointStore(conn)
        if operation == "update":
            await store.save_checkpoint("name", 1)
        await conn.execute(
            f"CREATE TRIGGER reject_checkpoint BEFORE {operation.upper()} ON event_checkpoints BEGIN SELECT RAISE(IGNORE); END"
        )
        await conn.commit()
        with pytest.raises(EventStoreError, match="acknowledgement"):
            await store.save_checkpoint("name", 2)
        assert await SqlCheckpointStore(reader).get_checkpoint("name") == (
            1 if operation == "update" else 0
        )
        assert not conn.in_transaction


@pytest.mark.asyncio
async def test_sqlite_list_supports_tuple_rows_and_does_not_coerce(tmp_path):
    async with aiosqlite.connect(tmp_path / "c.sqlite") as conn:
        await create_schema(conn)
        store = SqlCheckpointStore(conn)
        await store.save_checkpoint("a", 0)
        await store.save_checkpoint("b", 2)
        assert await store.list_checkpoints() == {"a": 0, "b": 2}


@pytest.mark.asyncio
async def test_sqlite_save_refuses_ambient_transaction_and_does_not_commit(tmp_path):
    path = tmp_path / "c.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as reader:
        await create_schema(conn)
        await conn.execute("CREATE TABLE data (value TEXT)")
        await conn.commit()
        await conn.execute("INSERT INTO data VALUES ('pending')")
        with pytest.raises(EventStoreError, match="idle dedicated connection"):
            await SqlCheckpointStore(conn).save_checkpoint("name", 1)
        assert await (await reader.execute("SELECT * FROM data")).fetchall() == []
        await conn.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, True, 0, 2])
async def test_invalid_sqlite_save_ack_rolls_back(tmp_path, count):
    path = tmp_path / "c.sqlite"
    async with aiosqlite.connect(path) as conn:
        await create_schema(conn)

        class Proxy:
            @property
            def in_transaction(self):
                return conn.in_transaction

            async def execute(self, *args):
                await conn.execute(*args)
                return SimpleNamespace(rowcount=count)

            async def commit(self):
                await conn.commit()

            async def rollback(self):
                await conn.rollback()

        with pytest.raises(EventStoreError, match="acknowledgement"):
            await SqlCheckpointStore(Proxy()).save_checkpoint("name", 1)
        assert await SqlCheckpointStore(conn).get_checkpoint("name") == 0


@pytest.mark.asyncio
async def test_sqlite_error_after_commit_is_an_unknown_outcome(tmp_path):
    path = tmp_path / "c.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as reader:
        await create_schema(conn)

        class Proxy:
            @property
            def in_transaction(self):
                return conn.in_transaction

            async def execute(self, *args):
                return await conn.execute(*args)

            async def commit(self):
                await conn.commit()
                raise RuntimeError("lost response")

            async def rollback(self):
                await conn.rollback()

        with pytest.raises(RuntimeError, match="lost response"):
            await SqlCheckpointStore(Proxy()).save_checkpoint("name", 8)
        assert await SqlCheckpointStore(reader).get_checkpoint("name") == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, True, -1, 1.5, "1"])
@pytest.mark.parametrize("backend", ["memory", "sql"])
async def test_invalid_checkpoint_save_argument_fails_before_mutation(value, backend):
    store = (
        InMemoryCheckpointStore()
        if backend == "memory"
        else SqlCheckpointStore(SimpleNamespace())
    )
    with pytest.raises(EventStoreError, match="non-negative integer"):
        await store.save_checkpoint("name", value)
    if backend == "memory":
        assert await store.get_checkpoint("name") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row", [(None,), (-1,), (True,), (1.5,), ("3",), (), (1, 2), {}]
)
async def test_postgres_invalid_read_row_is_rejected(row):
    conn = SimpleNamespace(fetchval=AsyncMock(), fetchrow=AsyncMock(return_value=row))
    with pytest.raises(
        EventStoreError, match=r"(Invalid checkpoint row|non-negative integer)"
    ):
        await SqlCheckpointStore(conn).get_checkpoint("name")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, True, "INSERT 0 0", "UPDATE 1", "INSERT 0 2"])
async def test_postgres_invalid_command_tag_is_not_acknowledged(status):
    conn = SimpleNamespace(
        fetchval=AsyncMock(),
        is_in_transaction=lambda: False,
        execute=AsyncMock(return_value=status),
    )
    with pytest.raises(EventStoreError, match="acknowledgement"):
        await SqlCheckpointStore(conn).save_checkpoint("name", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, 0, "ok", object()])
async def test_subscriber_stops_after_malformed_save_ack_even_if_store_wrote(result):
    class Checkpoints(InMemoryCheckpointStore):
        async def save_checkpoint(self, name, position):
            await super().save_checkpoint(name, position)
            return result

    checkpoint = Checkpoints()
    store = InMemoryEventStore()
    await store.append("s", [Event(label="a"), Event(label="b")])
    seen = []
    subscriber = EventSubscriber(
        event_store=store, checkpoint_store=checkpoint, checkpoint_interval=1
    )
    sub = await subscriber.subscribe("name", lambda event: seen.append(event.label))
    try:
        await subscriber.start()

        async def wait_error():
            while sub.state is not SubscriptionState.ERROR:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_error(), 5)
        assert seen == ["a"]
        assert await checkpoint.get_checkpoint("name") == 1
    finally:
        await subscriber.stop()


@pytest.mark.asyncio
async def test_suppressed_real_sqlite_checkpoint_stops_subscriber_before_next_event(
    tmp_path,
):
    async with aiosqlite.connect(tmp_path / "c.sqlite") as conn:
        await create_schema(conn)
        await conn.execute(
            "CREATE TRIGGER reject_checkpoint BEFORE INSERT ON event_checkpoints BEGIN SELECT RAISE(IGNORE); END"
        )
        await conn.commit()
        checkpoint = SqlCheckpointStore(conn)
        events = InMemoryEventStore()
        await events.append("s", [Event(label="a"), Event(label="b")])
        seen = []
        subscriber = EventSubscriber(
            event_store=events, checkpoint_store=checkpoint, checkpoint_interval=1
        )
        sub = await subscriber.subscribe("name", lambda event: seen.append(event.label))
        try:
            await subscriber.start()

            async def wait_error():
                while sub.state is not SubscriptionState.ERROR:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_error(), 5)
            assert seen == ["a"]
            assert await checkpoint.get_checkpoint("name") == 0
        finally:
            await subscriber.stop()


@pytest.mark.asyncio
async def test_cancel_before_sqlite_checkpoint_commit_attempts_rollback(tmp_path):
    path = tmp_path / "c.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as reader:
        await create_schema(conn)
        committing = asyncio.Event()

        class Proxy:
            @property
            def in_transaction(self):
                return conn.in_transaction

            async def execute(self, *args):
                return await conn.execute(*args)

            async def commit(self):
                committing.set()
                await asyncio.Event().wait()

            async def rollback(self):
                await conn.rollback()

        task = asyncio.create_task(
            SqlCheckpointStore(Proxy()).save_checkpoint("name", 1)
        )
        await asyncio.wait_for(committing.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await SqlCheckpointStore(reader).get_checkpoint("name") == 0
        assert not conn.in_transaction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows", [[("same", 1), ("same", 2)], [("name", None)], [(None, 1)], [("only",)]]
)
async def test_invalid_checkpoint_listing_is_not_partially_returned(rows):
    conn = SimpleNamespace(fetch=AsyncMock(return_value=rows))
    with pytest.raises(
        EventStoreError, match=r"(Invalid checkpoint list|non-negative integer)"
    ):
        await SqlCheckpointStore(conn).list_checkpoints()
