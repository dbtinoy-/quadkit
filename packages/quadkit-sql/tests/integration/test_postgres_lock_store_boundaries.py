"""PostgreSQL provider integration for atomic lease behavior."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.sql.stores.locks import DatabaseLockStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"), reason="live PostgreSQL required"
)
async def test_real_provider_acquire_expiry_owner_and_ambiguous_write():
    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    providers = [PostgresProvider(url) for _ in range(8)]
    await asyncio.gather(*(p.connect() for p in providers))
    table = "test_locks_" + uuid4().hex
    stores = [DatabaseLockStore(p, table, auto_create_tables=False) for p in providers]
    try:
        result = await providers[0].execute(
            f"CREATE TABLE {table} (lock_name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL)"
        )
        assert result.success
        outcomes = await asyncio.gather(
            *(store.acquire("resource", str(i), 60) for i, store in enumerate(stores))
        )
        assert outcomes.count(True) == 1
        owner = str(outcomes.index(True))
        assert not await stores[0].extend("resource", "wrong", 60)
        assert not await stores[0].release("resource", "wrong")
        assert await stores[0].extend("resource", owner, 60)
        assert (
            await providers[0].execute(
                f"UPDATE {table} SET expires_at = clock_timestamp() - interval '1 second' WHERE lock_name = $1",
                ["resource"],
            )
        ).success
        assert not await stores[0].extend("resource", owner, 60)
        assert not await stores[0].release("resource", owner)
        assert await stores[0].acquire("resource", "new", 60)
        assert not await stores[0].release("resource", owner)
        assert await stores[0].release("resource", "new")

        class LostReply:
            async def execute_query(self, sql, params=None):
                await providers[0].execute_query(sql, params)

        with pytest.raises(RuntimeError, match="outcome unknown"):
            await DatabaseLockStore(
                LostReply(), table, auto_create_tables=False
            ).acquire("resource", "uncertain", 60)
        assert not await stores[0].acquire("resource", "other", 60)
        assert await stores[0].release("resource", "uncertain")
    finally:
        await providers[0].execute(f"DROP TABLE IF EXISTS {table}")
        await asyncio.gather(*(p.disconnect() for p in providers))


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"), reason="live PostgreSQL required"
)
async def test_waiting_reclaim_starts_ttl_after_contention():
    import asyncpg

    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    provider = PostgresProvider(url)
    await provider.connect()
    table = "test_locks_" + uuid4().hex
    store = DatabaseLockStore(provider, table)
    conn = await asyncpg.connect(url)
    try:
        assert await store.acquire("x", "old", 60)
        tx = conn.transaction()
        await tx.start()
        await conn.execute(
            f"UPDATE {table} SET expires_at = clock_timestamp() - interval '1 second' WHERE lock_name = 'x'"
        )
        attempt = asyncio.create_task(store.acquire("x", "new", 1))
        await asyncio.sleep(1.2)
        assert not attempt.done()
        await tx.commit()
        assert await attempt
        row = await conn.fetchrow(
            f"SELECT owner, expires_at > clock_timestamp() AS live FROM {table} WHERE lock_name = 'x'"
        )
        assert row["owner"] == "new"
        assert row["live"]
    finally:
        await conn.close()
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.disconnect()
