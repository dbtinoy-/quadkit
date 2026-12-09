"""Owner-scoped lease release and idempotent checkpoint deletion boundaries."""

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


async def schema(conn):
    await conn.execute(
        "CREATE TABLE event_checkpoints (name TEXT PRIMARY KEY, position INTEGER NOT NULL, updated_at TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TABLE event_checkpoints_locks (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL)"
    )
    await conn.commit()


@pytest.mark.asyncio
async def test_memory_release_requires_owner_and_preserves_other_claim():
    store = InMemoryCheckpointStore()
    assert await store.acquire_lock("group", "owner")
    with pytest.raises(EventStoreError, match="release checkpoint lease"):
        await store.release_lock("group", "other")
    assert not await store.acquire_lock("group", "other")
    await store.release_lock("group", "owner")
    with pytest.raises(EventStoreError, match="release checkpoint lease"):
        await store.release_lock("group", "owner")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "owner"), [("", "owner"), ("name", ""), (None, "owner"), ("name", None)]
)
async def test_invalid_lease_release_identity_does_not_touch_storage(name, owner):
    conn = SimpleNamespace(fetchval=AsyncMock(), execute=AsyncMock())
    for store in (SqlCheckpointStore(conn), InMemoryCheckpointStore()):
        with pytest.raises(ValueError, match="lease name and owner"):
            await store.release_lock(name, owner)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["checkpoint", "lease"])
async def test_sqlite_delete_refuses_ambient_transaction(tmp_path, method):
    path = tmp_path / "db.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as observer:
        await schema(conn)
        store = SqlCheckpointStore(conn)
        await store.save_checkpoint("checkpoint", 1)
        assert await store.acquire_lock("group", "owner")
        await conn.execute("CREATE TABLE business (value TEXT)")
        await conn.commit()
        await conn.execute("INSERT INTO business VALUES ('pending')")
        operation = (
            store.delete_checkpoint("checkpoint")
            if method == "checkpoint"
            else store.release_lock("group", "owner")
        )
        with pytest.raises(EventStoreError, match="idle dedicated connection"):
            await operation
        assert await (await observer.execute("SELECT * FROM business")).fetchall() == []
        await conn.rollback()
        assert await store.get_checkpoint("checkpoint") == 1
        assert not await SqlCheckpointStore(observer).acquire_lock("group", "other")


@pytest.mark.asyncio
async def test_sqlite_release_trigger_suppression_is_not_reported_as_success(tmp_path):
    async with aiosqlite.connect(tmp_path / "db.sqlite") as conn:
        await schema(conn)
        store = SqlCheckpointStore(conn)
        assert await store.acquire_lock("group", "owner")
        await conn.execute(
            "CREATE TRIGGER ignore_lease BEFORE DELETE ON event_checkpoints_locks BEGIN SELECT RAISE(IGNORE); END"
        )
        await conn.commit()
        with pytest.raises(EventStoreError, match="deletion acknowledgement"):
            await store.release_lock("group", "owner")
        row = await (
            await conn.execute("SELECT owner FROM event_checkpoints_locks")
        ).fetchone()
        assert row == ("owner",)


@pytest.mark.asyncio
async def test_zero_checkpoint_delete_is_not_proof_the_row_is_absent(tmp_path):
    async with aiosqlite.connect(tmp_path / "db.sqlite") as conn:
        await schema(conn)
        store = SqlCheckpointStore(conn)
        await store.save_checkpoint("name", 4)
        await conn.execute(
            "CREATE TRIGGER ignore_checkpoint BEFORE DELETE ON event_checkpoints BEGIN SELECT RAISE(IGNORE); END"
        )
        await conn.commit()
        # Zero rows is permitted for idempotent deletion and can also mean suppression.
        await store.delete_checkpoint("name")
        assert await store.get_checkpoint("name") == 4
        await store.delete_checkpoint("missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["checkpoint", "lease"])
@pytest.mark.parametrize("count", [True, None, -1, 2])
async def test_sqlite_malformed_delete_ack_rolls_back(tmp_path, method, count):
    async with aiosqlite.connect(tmp_path / "db.sqlite") as conn:
        await schema(conn)
        store = SqlCheckpointStore(conn)
        await store.save_checkpoint("name", 4)
        assert await store.acquire_lock("group", "owner")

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

        guarded = SqlCheckpointStore(Proxy())
        operation = (
            guarded.delete_checkpoint("name")
            if method == "checkpoint"
            else guarded.release_lock("group", "owner")
        )
        with pytest.raises(EventStoreError, match="deletion acknowledgement"):
            await operation
        assert await store.get_checkpoint("name") == 4
        assert not await store.acquire_lock("group", "other")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["checkpoint", "lease"])
async def test_sqlite_delete_error_after_commit_has_unknown_outcome(tmp_path, method):
    path = tmp_path / "db.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as reader:
        await schema(conn)
        store = SqlCheckpointStore(conn)
        await store.save_checkpoint("name", 4)
        assert await store.acquire_lock("group", "owner")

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

        guarded = SqlCheckpointStore(Proxy())
        operation = (
            guarded.delete_checkpoint("name")
            if method == "checkpoint"
            else guarded.release_lock("group", "owner")
        )
        with pytest.raises(RuntimeError, match="lost response"):
            await operation
        if method == "checkpoint":
            assert await SqlCheckpointStore(reader).get_checkpoint("name") == 0
        else:
            assert await SqlCheckpointStore(reader).acquire_lock("group", "other")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["checkpoint", "lease"])
async def test_sqlite_cancel_before_commit_attempts_rollback(tmp_path, method):
    path = tmp_path / "db.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as reader:
        await schema(conn)
        store = SqlCheckpointStore(conn)
        await store.save_checkpoint("name", 4)
        assert await store.acquire_lock("group", "owner")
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

        guarded = SqlCheckpointStore(Proxy())
        operation = (
            guarded.delete_checkpoint("name")
            if method == "checkpoint"
            else guarded.release_lock("group", "owner")
        )
        task = asyncio.create_task(operation)
        await asyncio.wait_for(committing.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await SqlCheckpointStore(reader).get_checkpoint("name") == 4
        assert not await SqlCheckpointStore(reader).acquire_lock("group", "other")
        assert not conn.in_transaction


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["checkpoint", "lease"])
@pytest.mark.parametrize(
    "status", [None, True, "DELETE 2", "DELETE -1", "UPDATE 1", "DELETE 01"]
)
async def test_postgres_invalid_delete_status_is_rejected(method, status):
    conn = SimpleNamespace(
        fetchval=AsyncMock(),
        is_in_transaction=lambda: False,
        execute=AsyncMock(return_value=status),
    )
    store = SqlCheckpointStore(conn)
    operation = (
        store.delete_checkpoint("name")
        if method == "checkpoint"
        else store.release_lock("group", "owner")
    )
    with pytest.raises(EventStoreError, match="deletion acknowledgement"):
        await operation


@pytest.mark.asyncio
async def test_postgres_zero_release_is_rejected_but_checkpoint_delete_is_idempotent():
    conn = SimpleNamespace(
        fetchval=AsyncMock(),
        is_in_transaction=lambda: False,
        execute=AsyncMock(return_value="DELETE 0"),
    )
    store = SqlCheckpointStore(conn)
    await store.delete_checkpoint("name")
    with pytest.raises(EventStoreError, match="deletion acknowledgement"):
        await store.release_lock("group", "owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, 0, "ok", object()])
async def test_subscriber_stops_after_malformed_release_ack(result):
    class Checkpoints(InMemoryCheckpointStore):
        async def release_lock(self, name, owner):
            await super().release_lock(name, owner)
            return result

    checkpoint = Checkpoints()
    store = InMemoryEventStore()
    await store.append("s", [Event(label="first")])
    seen = []
    subscriber = EventSubscriber(
        event_store=store,
        checkpoint_store=checkpoint,
        checkpoint_interval=1,
        total_partitions=1,
    )
    sub = await subscriber.subscribe(
        "name", lambda event: seen.append(event.label), group_id="g", partition=0
    )
    try:
        await subscriber.start()

        async def wait_error():
            while sub.state is not SubscriptionState.ERROR:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_error(), 5)
        assert seen == ["first"]
        await store.append("s", [Event(label="later")])
        assert await checkpoint.get_checkpoint("sub:g:name:0") == 1
        assert not subscriber._tasks
    finally:
        await subscriber.stop()
