"""Atomic SQLite checkpoint claims and their transaction boundaries."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.checkpoints import (
    InMemoryCheckpointStore,
    SqlCheckpointStore,
)


async def schema(conn):
    await conn.execute(
        "CREATE TABLE event_checkpoints_locks (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL)"
    )
    await conn.commit()


@pytest.mark.asyncio
async def test_many_independent_sqlite_claimants_have_one_winner(tmp_path):
    path = tmp_path / "leases.sqlite"
    connections = [await aiosqlite.connect(path) for _ in range(8)]
    try:
        await schema(connections[0])
        stores = [SqlCheckpointStore(conn) for conn in connections]
        for i in range(10):
            results = await asyncio.gather(
                *(
                    store.acquire_lock("group", f"owner-{i}-{n}")
                    for n, store in enumerate(stores)
                )
            )
            assert sum(results) == 1
            winner = results.index(True)
            assert not await stores[(winner + 1) % len(stores)].acquire_lock(
                "group", "other"
            )
            await stores[winner].release_lock("group", f"owner-{i}-{winner}")
    finally:
        await asyncio.gather(*(conn.close() for conn in connections))


@pytest.mark.asyncio
async def test_sqlite_renew_takeover_and_stale_release(tmp_path):
    path = tmp_path / "leases.sqlite"
    async with aiosqlite.connect(path) as first, aiosqlite.connect(path) as second:
        await schema(first)
        a, b = SqlCheckpointStore(first), SqlCheckpointStore(second)
        assert await a.acquire_lock("g", "a")
        assert await a.acquire_lock("g", "a")
        assert not await b.acquire_lock("g", "b")
        await first.execute(
            "UPDATE event_checkpoints_locks SET expires_at = 0 WHERE name = ?", ("g",)
        )
        await first.commit()
        assert await b.acquire_lock("g", "b")
        with pytest.raises(EventStoreError, match="deletion acknowledgement"):
            await a.release_lock("g", "a")
        row = await (
            await second.execute(
                "SELECT owner FROM event_checkpoints_locks WHERE name = ?", ("g",)
            )
        ).fetchone()
        assert row == ("b",)
        await b.release_lock("g", "b")
        assert await a.acquire_lock("g", "a")


@pytest.mark.asyncio
async def test_sqlite_claim_refuses_ambient_transaction_without_committing(tmp_path):
    path = tmp_path / "leases.sqlite"
    async with aiosqlite.connect(path) as first, aiosqlite.connect(path) as observer:
        await schema(first)
        await first.execute("CREATE TABLE data (value TEXT)")
        await first.commit()
        await first.execute("INSERT INTO data VALUES ('uncommitted')")
        with pytest.raises(EventStoreError, match="idle dedicated connection"):
            await SqlCheckpointStore(first).acquire_lock("g", "a")
        assert await (await observer.execute("SELECT value FROM data")).fetchall() == []
        await first.rollback()
        assert await (await first.execute("SELECT value FROM data")).fetchall() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [True, -1, 2, None])
async def test_malformed_sqlite_ack_rolls_back_before_return(tmp_path, count):
    path = tmp_path / "leases.sqlite"
    async with aiosqlite.connect(path) as conn:
        await schema(conn)

        class Proxy:
            @property
            def in_transaction(self):
                return conn.in_transaction

            async def execute(self, *args):
                await conn.execute(*args)
                return type("Cursor", (), {"rowcount": count})()

            async def commit(self):
                await conn.commit()

            async def rollback(self):
                await conn.rollback()

        with pytest.raises(EventStoreError, match="acknowledgement"):
            await SqlCheckpointStore(Proxy()).acquire_lock("g", "a")
        assert (
            await (
                await conn.execute("SELECT * FROM event_checkpoints_locks")
            ).fetchall()
            == []
        )


@pytest.mark.asyncio
async def test_commit_exception_can_follow_a_committed_claim(tmp_path):
    path = tmp_path / "leases.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as observer:
        await schema(conn)

        class Proxy:
            @property
            def in_transaction(self):
                return conn.in_transaction

            async def execute(self, *args):
                return await conn.execute(*args)

            async def commit(self):
                await conn.commit()
                raise RuntimeError("lost commit response")

            async def rollback(self):
                await conn.rollback()

        with pytest.raises(RuntimeError, match="lost commit response"):
            await SqlCheckpointStore(Proxy()).acquire_lock("g", "a")
        row = await (
            await observer.execute("SELECT owner FROM event_checkpoints_locks")
        ).fetchone()
        assert row == ("a",)


@pytest.mark.asyncio
async def test_expired_before_acknowledgement_is_not_reported_as_acquired(
    tmp_path, monkeypatch
):
    from quadkit.events.stores import checkpoints

    path = tmp_path / "leases.sqlite"
    async with aiosqlite.connect(path) as conn:
        await schema(conn)
        entered, release = asyncio.Event(), asyncio.Event()
        now = datetime(2030, 1, 1, tzinfo=UTC)
        current = [now]
        monkeypatch.setattr(checkpoints.ambient_clock, "now", lambda: current[0])

        class Proxy:
            @property
            def in_transaction(self):
                return conn.in_transaction

            async def execute(self, *args):
                entered.set()
                await release.wait()
                return await conn.execute(*args)

            async def commit(self):
                await conn.commit()

            async def rollback(self):
                await conn.rollback()

        task = asyncio.create_task(
            SqlCheckpointStore(Proxy()).acquire_lock("g", "a", timeout=1)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            current[0] = now + timedelta(seconds=2)
            release.set()
            assert await asyncio.wait_for(task, 5) is False
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeout", [0, -1, True, float("nan"), float("inf"), "1", 10**400]
)
@pytest.mark.parametrize("store_type", ["memory", "sqlite", "postgres"])
async def test_invalid_timeout_rejected_before_store_access(timeout, store_type):
    if store_type == "memory":
        store = InMemoryCheckpointStore()
    else:

        class Fake:
            fetchval = AsyncMock() if store_type == "postgres" else None

        connection = Fake()
        if store_type == "sqlite":
            del Fake.fetchval
        store = SqlCheckpointStore(connection)
    with pytest.raises(ValueError, match="timeout"):
        await store.acquire_lock("g", "owner", timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "owner"), [("", "x"), ("g", ""), (None, "x"), ("g", None)]
)
async def test_invalid_identity_rejected(name, owner):
    with pytest.raises(ValueError, match="nonempty strings"):
        await InMemoryCheckpointStore().acquire_lock(name, owner)


@pytest.mark.asyncio
async def test_cancel_before_sqlite_commit_attempts_rollback(tmp_path):
    path = tmp_path / "leases.sqlite"
    async with aiosqlite.connect(path) as conn, aiosqlite.connect(path) as observer:
        await schema(conn)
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

        task = asyncio.create_task(SqlCheckpointStore(Proxy()).acquire_lock("g", "a"))
        await asyncio.wait_for(committing.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (
            await (
                await observer.execute("SELECT * FROM event_checkpoints_locks")
            ).fetchall()
            == []
        )
        assert not conn.in_transaction


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [False, True, 1, "other"])
async def test_malformed_postgres_ack_is_not_success(ack):
    class Fake:
        def is_in_transaction(self):
            return False

        async def fetchval(self, *args):
            return ack

    with pytest.raises(EventStoreError, match="acknowledgement"):
        await SqlCheckpointStore(Fake()).acquire_lock("g", "a")
