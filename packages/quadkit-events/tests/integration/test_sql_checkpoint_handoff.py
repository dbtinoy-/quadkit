"""Sequential group handoff using two real PostgreSQL checkpoint connections."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest

from quadkit.events.messages.event import Event
from quadkit.events.stores.checkpoints import SqlCheckpointStore
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.streaming.subscriber import EventSubscriber

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


async def wait_for(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 10)


async def shutdown(subscriber):
    await subscriber.stop()


@pytest.mark.asyncio
async def test_real_postgres_checkpoint_handoff_after_stale_registration():
    table = f"checkpoint_{uuid4().hex}"
    conn_a = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    conn_b = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    first = second = None
    try:
        await conn_a.execute(
            f'CREATE TABLE "{table}" (name TEXT PRIMARY KEY, position BIGINT NOT NULL, updated_at TIMESTAMPTZ NOT NULL)'
        )
        await conn_a.execute(
            f'CREATE TABLE "{table}_locks" (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)'
        )
        checkpoint_a, checkpoint_b = (
            SqlCheckpointStore(conn_a, table),
            SqlCheckpointStore(conn_b, table),
        )
        store = InMemoryEventStore()
        await store.append("s", [Event(label="a"), Event(label="b")])
        received_a, received_b = [], []
        first = EventSubscriber(
            event_store=store,
            checkpoint_store=checkpoint_a,
            checkpoint_interval=1,
            total_partitions=1,
        )
        second = EventSubscriber(
            event_store=store,
            checkpoint_store=checkpoint_b,
            checkpoint_interval=1,
            total_partitions=1,
        )
        sub_a = await first.subscribe(
            "items", lambda e: received_a.append(e.label), group_id="g", partition=0
        )
        sub_b = await second.subscribe(
            "items", lambda e: received_b.append(e.label), group_id="g", partition=0
        )
        assert sub_a.position == sub_b.position == 0
        await first.start()
        await wait_for(lambda: sub_a.position == 2)
        await shutdown(first)
        assert received_a == ["a", "b"]
        assert await checkpoint_b.get_checkpoint("sub:g:items:0") == 2
        await second.start()
        await wait_for(lambda: sub_b.position == 2)
        assert received_b == []
        await store.append("s", [Event(label="c")])
        await wait_for(lambda: received_b == ["c"])
        await shutdown(second)
        assert await checkpoint_a.get_checkpoint("sub:g:items:0") == 3
        await checkpoint_b.delete_checkpoint("sub:g:items:0")
        assert await checkpoint_a.get_checkpoint("sub:g:items:0") == 0
    finally:
        if first is not None:
            await shutdown(first)
        if second is not None:
            await shutdown(second)
        await conn_a.execute(f'DROP TABLE IF EXISTS "{table}_locks"')
        await conn_a.execute(f'DROP TABLE IF EXISTS "{table}"')
        await conn_b.close()
        await conn_a.close()


@pytest.mark.asyncio
async def test_postgres_atomic_claim_and_transaction_boundaries():
    from quadkit.events.exceptions import EventStoreError

    table = f"checkpoint_{uuid4().hex}"
    first = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    try:
        await first.execute(
            f'CREATE TABLE "{table}_locks" (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)'
        )
        a, b = SqlCheckpointStore(first, table), SqlCheckpointStore(second, table)
        for i in range(10):
            results = await asyncio.gather(
                a.acquire_lock("group", f"a-{i}"), b.acquire_lock("group", f"b-{i}")
            )
            assert sum(results) == 1
            if results[0]:
                await a.release_lock("group", f"a-{i}")
            else:
                await b.release_lock("group", f"b-{i}")
        assert await a.acquire_lock("group", "a")
        assert not await b.acquire_lock("group", "b")
        await first.execute(
            f'UPDATE "{table}_locks" SET expires_at = 0 WHERE name = $1', "group"
        )
        assert await b.acquire_lock("group", "b")
        with pytest.raises(EventStoreError, match="deletion acknowledgement"):
            await a.release_lock("group", "a")
        assert (
            await second.fetchval(
                f'SELECT owner FROM "{table}_locks" WHERE name = $1', "group"
            )
            == "b"
        )
        await b.release_lock("group", "b")
        async with first.transaction():
            with pytest.raises(EventStoreError, match="idle dedicated connection"):
                await a.acquire_lock("group", "a")
        assert (
            await second.fetchval(
                f'SELECT owner FROM "{table}_locks" WHERE name = $1', "group"
            )
            is None
        )

        class LostResponse:
            def is_in_transaction(self):
                return first.is_in_transaction()

            async def fetchval(self, *args):
                await first.fetchval(*args)
                raise RuntimeError("lost response")

        with pytest.raises(RuntimeError, match="lost response"):
            await SqlCheckpointStore(LostResponse(), table).acquire_lock("group", "a")
        assert (
            await second.fetchval(
                f'SELECT owner FROM "{table}_locks" WHERE name = $1', "group"
            )
            == "a"
        )
    finally:
        await first.execute(f'DROP TABLE IF EXISTS "{table}_locks"')
        await second.close()
        await first.close()


@pytest.mark.asyncio
async def test_postgres_claim_expired_while_waiting_is_not_reported_acquired(
    monkeypatch,
):
    from datetime import UTC, datetime, timedelta

    from quadkit.events.stores import checkpoints

    table = f"checkpoint_{uuid4().hex}"
    first = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    task = None
    transaction = None
    try:
        await first.execute(
            f'CREATE TABLE "{table}_locks" (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)'
        )
        await first.execute(
            f'INSERT INTO "{table}_locks" VALUES ($1, $2, $3)', "group", "old", 0.0
        )
        transaction = first.transaction()
        await transaction.start()
        await first.fetchval(
            f'SELECT name FROM "{table}_locks" WHERE name = $1 FOR UPDATE', "group"
        )
        started = asyncio.Event()
        now = datetime(2030, 1, 1, tzinfo=UTC)
        current = [now]
        monkeypatch.setattr(checkpoints.ambient_clock, "now", lambda: current[0])

        class Proxy:
            def is_in_transaction(self):
                return second.is_in_transaction()

            async def fetchval(self, *args):
                started.set()
                return await second.fetchval(*args)

        task = asyncio.create_task(
            SqlCheckpointStore(Proxy(), table).acquire_lock("group", "new", timeout=1)
        )
        await asyncio.wait_for(started.wait(), 10)
        current[0] = now + timedelta(seconds=2)
        await transaction.commit()
        transaction = None
        assert await asyncio.wait_for(task, 10) is False
        assert (
            await first.fetchval(
                f'SELECT owner FROM "{table}_locks" WHERE name = $1', "group"
            )
            == "new"
        )
    finally:
        if transaction is not None:
            await transaction.rollback()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await first.execute(f'DROP TABLE IF EXISTS "{table}_locks"')
        await second.close()
        await first.close()
