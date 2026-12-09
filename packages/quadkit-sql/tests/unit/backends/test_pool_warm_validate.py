"""Unit tests for backend pool warm/validate_connections methods."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest


def _sqlite_pool():
    from quadkit.sql.backends.sqlite import _pool as mod

    pool = mod.SQLiteConnectionPool.__new__(mod.SQLiteConnectionPool)
    pool._conn = None
    pool.initialize = AsyncMock(side_effect=lambda: setattr(pool, "_conn", MagicMock()))
    return pool


def _postgres_pool():
    from quadkit.sql.backends import postgres as mod

    pool = mod.PostgresConnectionPool.__new__(mod.PostgresConnectionPool)
    pool._pool = None
    pool.min_size = 1

    async def _init():
        pool._pool = MagicMock()

    pool.initialize = AsyncMock(side_effect=_init)
    cm = MagicMock()
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=None)
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.get_connection = MagicMock(return_value=cm)
    pool._cm = cm
    pool._conn = conn
    return pool


def _mysql_pool():
    from quadkit.sql.backends.mysql import _pool as mod

    pool = mod.MySQLConnectionPool.__new__(mod.MySQLConnectionPool)
    pool._pool = None
    pool.min_size = 1

    async def _init():
        pool._pool = MagicMock()

    pool.initialize = AsyncMock(side_effect=_init)
    cm = MagicMock()
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=None)
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.get_connection = MagicMock(return_value=cm)
    pool._cm = cm
    pool._conn = conn
    return pool


@pytest.mark.asyncio
async def test_sqlite_validate_connections_returns_1_when_healthy():
    pool = _sqlite_pool()
    conn = MagicMock()
    cursor = MagicMock()
    cursor.close = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value=cursor)
    pool._conn = conn
    pool.initialize = AsyncMock()
    assert await pool.validate_connections() == 1


@pytest.mark.asyncio
async def test_sqlite_validate_connections_returns_0_on_failure():
    pool = _sqlite_pool()
    pool.initialize = AsyncMock(side_effect=RuntimeError("db down"))
    assert await pool.validate_connections() == 0


@pytest.mark.asyncio
async def test_sqlite_warm_initializes_and_validates():
    pool = _sqlite_pool()
    conn = MagicMock()
    cursor = MagicMock()
    cursor.close = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value=cursor)

    async def _init():
        pool._conn = conn

    pool.initialize = AsyncMock(side_effect=_init)
    await pool.warm()
    pool.initialize.assert_awaited()


@pytest.mark.asyncio
async def test_postgres_validate_connections_healthy():
    pool = _postgres_pool()
    pool._pool = MagicMock()
    assert await pool.validate_connections() == 1
    pool._conn.execute.assert_awaited()


@pytest.mark.asyncio
async def test_postgres_validate_connections_failure_returns_0():
    pool = _postgres_pool()
    pool._pool = MagicMock()
    pool._conn.execute = AsyncMock(side_effect=RuntimeError("bad"))
    pool.get_connection.return_value.__aenter__ = AsyncMock(return_value=pool._conn)
    assert await pool.validate_connections() == 0


@pytest.mark.asyncio
async def test_mysql_warm_initializes_and_executes():
    pool = _mysql_pool()
    await pool.warm(count=1)
    pool.initialize.assert_awaited()
    pool._conn.execute.assert_awaited()
