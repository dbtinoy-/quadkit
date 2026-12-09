"""Processed-marker behavior against memory and an actual SQLite connection."""

from uuid import uuid4

import aiosqlite
import pytest

from quadkit.events.stores import idempotency
from quadkit.events.stores.idempotency import (
    InMemoryIdempotencyStore,
    SqlIdempotencyStore,
)


@pytest.fixture(params=["memory", "sqlite"])
async def store(request):
    if request.param == "memory":
        yield InMemoryIdempotencyStore()
    else:
        async with aiosqlite.connect(":memory:") as conn:
            await conn.execute(
                "CREATE TABLE event_idempotency (consumer_id TEXT NOT NULL, "
                "message_id TEXT NOT NULL, expires_at REAL, PRIMARY KEY (consumer_id, message_id))"
            )
            yield SqlIdempotencyStore(conn)


@pytest.mark.asyncio
async def test_permanent_expiring_upsert_and_cleanup(store, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(idempotency.ambient_clock, "timestamp", lambda: now[0])
    message = uuid4()
    assert not await store.is_processed("a", message)
    await store.mark_processed("a", message)
    assert await store.is_processed("a", str(message))
    assert not await store.is_processed("b", message)
    await store.mark_processed("a", message, 5)
    await store.mark_processed("b", message, 5)
    now[0] = 105.0
    assert not await store.is_processed("a", message)
    # In-memory reads eagerly remove expiry; SQL reads leave it for cleanup.
    expected = 1 if isinstance(store, InMemoryIdempotencyStore) else 2
    assert await store.clear_expired() == expected
    await store.mark_processed("a", message, 2)
    await store.mark_processed("a", message)
    now[0] = 1000
    assert await store.is_processed("a", message)
    assert await store.clear_expired() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ttl", [True, False, 0, -1, float("nan"), float("inf"), "5", 10**1000]
)
async def test_invalid_expiry_preserves_marker(store, ttl):
    await store.mark_processed("a", "message")
    with pytest.raises(ValueError, match="expires_in"):
        await store.mark_processed("a", "message", ttl)
    assert await store.is_processed("a", "message")


@pytest.mark.asyncio
async def test_sqlite_upsert_does_not_replace_row_and_commits_connection():
    async with aiosqlite.connect(":memory:") as conn:
        await conn.execute(
            "CREATE TABLE event_idempotency (consumer_id TEXT, message_id TEXT, expires_at REAL, extra TEXT DEFAULT 'preserve', PRIMARY KEY (consumer_id, message_id))"
        )
        await conn.execute("CREATE TABLE other (value TEXT)")
        await conn.execute("INSERT INTO other VALUES ('committed too')")
        store = SqlIdempotencyStore(conn)
        await store.mark_processed("a", "m")
        await store.mark_processed("a", "m", 60)
        await conn.rollback()
        async with conn.execute("SELECT extra FROM event_idempotency") as cursor:
            assert await cursor.fetchone() == ("preserve",)
        async with conn.execute("SELECT value FROM other") as cursor:
            assert await cursor.fetchone() == ("committed too",)


@pytest.mark.asyncio
async def test_bad_provider_replies_are_not_silently_accepted():
    class BadPg:
        async def fetchval(self, *args):
            return True

        async def execute(self, *args):
            return "DELETE nope"

    store = SqlIdempotencyStore(BadPg())
    with pytest.raises(RuntimeError, match="read response"):
        await store.is_processed("a", "m")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await store.mark_processed("a", "m")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await store.clear_expired()


@pytest.mark.asyncio
async def test_sqlite_suppressed_write_is_reported():
    async with aiosqlite.connect(":memory:") as conn:
        await conn.execute(
            "CREATE TABLE event_idempotency (consumer_id TEXT, message_id TEXT, expires_at REAL, PRIMARY KEY (consumer_id, message_id))"
        )
        await conn.execute(
            "CREATE TRIGGER suppress_marker BEFORE INSERT ON event_idempotency BEGIN SELECT RAISE(IGNORE); END"
        )
        store = SqlIdempotencyStore(conn)
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await store.mark_processed("a", "m")
        assert not await store.is_processed("a", "m")


@pytest.mark.asyncio
async def test_invalid_clock_fails_without_mutating(monkeypatch):
    store = InMemoryIdempotencyStore()
    await store.mark_processed("a", "m", 5)
    monkeypatch.setattr(idempotency.ambient_clock, "timestamp", lambda: float("nan"))
    with pytest.raises(RuntimeError, match="clock"):
        await store.is_processed("a", "m")
    with pytest.raises(RuntimeError, match="clock"):
        await store.clear_expired()
    assert ("a", "m") in store._entries


@pytest.mark.asyncio
async def test_expiry_below_clock_precision_is_rejected(store, monkeypatch):
    monkeypatch.setattr(idempotency.ambient_clock, "timestamp", lambda: 1_700_000_000.0)
    await store.mark_processed("a", "m")
    with pytest.raises(ValueError, match="expires_in"):
        await store.mark_processed("a", "m", 1e-30)
    assert await store.is_processed("a", "m")
