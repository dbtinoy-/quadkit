"""Run with QUADKIT_TEST_POSTGRES_URL against a disposable PostgreSQL database."""

import os

import pytest

pytestmark = pytest.mark.integration

asyncpg = pytest.importorskip("asyncpg")

from quadkit.events.stores import idempotency
from quadkit.events.stores.idempotency import SqlIdempotencyStore


@pytest.mark.asyncio
async def test_postgres_markers_expiry_and_transaction(monkeypatch):
    dsn = os.getenv("QUADKIT_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("QUADKIT_TEST_POSTGRES_URL not configured")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "CREATE TEMP TABLE event_idempotency (consumer_id TEXT NOT NULL, message_id TEXT NOT NULL, expires_at DOUBLE PRECISION, PRIMARY KEY (consumer_id, message_id))"
        )
        now = [100.0]
        monkeypatch.setattr(idempotency.ambient_clock, "timestamp", lambda: now[0])
        store = SqlIdempotencyStore(conn)
        async with conn.transaction():
            await store.mark_processed("a", "m")
            assert await store.is_processed("a", "m")
            await store.mark_processed("a", "m", 5)
            await store.mark_processed("b", "m", 5)
            now[0] = 105
            assert not await store.is_processed("a", "m")
            assert await store.clear_expired() == 2
        transaction = conn.transaction()
        await transaction.start()
        await store.mark_processed("a", "rolled-back")
        await transaction.rollback()
        assert not await store.is_processed("a", "rolled-back")
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_postgres_suppressed_write_is_reported():
    dsn = os.getenv("QUADKIT_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("QUADKIT_TEST_POSTGRES_URL not configured")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "CREATE TEMP TABLE event_idempotency (consumer_id TEXT, message_id TEXT, expires_at DOUBLE PRECISION, PRIMARY KEY (consumer_id, message_id))"
        )
        await conn.execute(
            "CREATE FUNCTION pg_temp.suppress_marker() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
        )
        await conn.execute(
            "CREATE TRIGGER suppress_marker BEFORE INSERT ON event_idempotency FOR EACH ROW EXECUTE FUNCTION pg_temp.suppress_marker()"
        )
        store = SqlIdempotencyStore(conn)
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await store.mark_processed("a", "m")
        assert not await store.is_processed("a", "m")
    finally:
        await conn.close()
