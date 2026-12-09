"""Database lock ownership against real SQLite and PostgreSQL drivers."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import time
from uuid import uuid4

import pytest

from quadkit.tasks.concurrency.database_locking import DatabaseLockManager


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["sqlite", "postgres", "postgres-service"])
async def test_concurrent_claims_and_same_label_takeover(
    backend: str, tmp_path: Path
) -> None:
    """Only one contender acquires; stale tokens cannot touch a later lease."""
    pytest.importorskip("aiosqlite")
    table = f"qk_lock_{uuid4().hex}"
    if backend == "sqlite":
        from quadkit.sql.providers.sqlite_provider import SQLiteProvider

        first = SQLiteProvider(str(tmp_path / "locks.sqlite"))
        second = SQLiteProvider(str(tmp_path / "locks.sqlite"))
        await first.connect()
        await second.connect()
    else:
        url = os.environ.get("TEST_POSTGRES_DSN")
        if not url:
            pytest.skip("TEST_POSTGRES_DSN is required")
        pytest.importorskip("asyncpg")
        if backend == "postgres-service":
            from quadkit.sql.providers.database_service import DatabaseService

            first, second = DatabaseService(url=url), DatabaseService(url=url)
            await first.boot()
            await second.boot()
        else:
            from quadkit.sql.providers.postgres_provider import PostgresProvider

            first, second = PostgresProvider(url), PostgresProvider(url)
            await first.connect()
            await second.connect()
    clock = [1_000_000.0]
    try:
        a = DatabaseLockManager(first, table=table, clock=lambda: clock[0])
        b = DatabaseLockManager(second, table=table, clock=lambda: clock[0])
        await a.ensure_table()
        await b.ensure_table()
        claims = await asyncio.gather(
            *(m.acquire("job", "same-holder", 5) for m in [a, b] * 15)
        )
        winners = [claim for claim in claims if claim is not None]
        assert len(winners) == 1
        original = winners[0]
        clock[0] += 6
        assert await original.renew() is False
        successor = await b.acquire("job", "same-holder", 5)
        assert successor is not None
        assert await original.renew() is False
        assert await original.release() is False
        assert (await a.snapshot("job")).held
        assert await successor.renew() is True
        assert await successor.release() is True
        assert not (await a.snapshot("job")).held
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        if backend == "postgres-service":
            await first.shutdown()
            await second.shutdown()
        else:
            await first.disconnect()
            await second.disconnect()


@pytest.mark.integration
@pytest.mark.parametrize("operation", ["acquire", "renew"])
async def test_postgres_row_lock_wait_does_not_report_expired_lease(
    operation: str,
) -> None:
    """A database statement that waited past the lease must not grant ownership."""
    url = os.environ.get("TEST_POSTGRES_DSN")
    if not url:
        pytest.skip("TEST_POSTGRES_DSN is required")
    asyncpg = pytest.importorskip("asyncpg")
    from quadkit.sql.providers.postgres_provider import PostgresProvider

    table = f"qk_lock_{uuid4().hex}"
    db = PostgresProvider(url)
    await db.connect()
    blocker = await asyncpg.connect(url)
    try:
        manager = DatabaseLockManager(db, table=table)
        old = await manager.acquire("job", "holder", 2.0)
        assert old is not None
        if operation == "acquire":
            await db.execute_modify(
                f"UPDATE {table} SET locked_until = $1 WHERE lock_key = $2",  # noqa: S608 — generated identifier
                [time.time() - 1, "job"],
            )
        tx = blocker.transaction()
        await tx.start()
        await blocker.fetchrow(
            f"SELECT lock_key FROM {table} WHERE lock_key = $1 FOR UPDATE", "job"
        )  # noqa: S608 — generated identifier
        pending = asyncio.create_task(
            manager.acquire("job", "next", 0.8)
            if operation == "acquire"
            else old.renew(5)
        )
        try:
            await asyncio.sleep(1.0 if operation == "acquire" else 2.2)
            assert not pending.done()
        finally:
            await tx.commit()
        result = await asyncio.wait_for(pending, 5)
        assert result is None if operation == "acquire" else result is False
        assert not (await manager.snapshot("job")).held
    finally:
        await blocker.close()
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_sqlalchemy_session_commits_lock_writes(
    backend: str, tmp_path: Path
) -> None:
    """A session context that does not autocommit still persists lock writes."""
    from contextlib import asynccontextmanager
    from typing import Any

    pytest.importorskip("greenlet")
    sqlalchemy = pytest.importorskip("sqlalchemy.ext.asyncio")
    if backend == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path / 'sessions.sqlite'}"
    else:
        dsn = os.environ.get("TEST_POSTGRES_DSN")
        if not dsn:
            pytest.skip("TEST_POSTGRES_DSN is required")
        pytest.importorskip("asyncpg")
        url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    table = f"qk_lock_{uuid4().hex}"
    engine = sqlalchemy.create_async_engine(url)
    factory = sqlalchemy.async_sessionmaker(engine)

    class Provider:
        name = backend

        @asynccontextmanager
        async def session(self) -> Any:
            async with factory() as session:
                yield session

    try:
        manager = DatabaseLockManager(Provider(), table=table)
        handle = await manager.acquire("job", "owner")
        assert handle is not None
        assert (await manager.snapshot("job")).held
        assert await handle.renew()
        assert await handle.release()
        assert not (await manager.snapshot("job")).held
    finally:
        from sqlalchemy import text

        async with engine.begin() as connection:
            await connection.execute(text(f"DROP TABLE IF EXISTS {table}"))  # noqa: S608 — generated identifier
        await engine.dispose()
