"""Unit tests for DatabaseDriver protocol methods added for provider completeness."""

from __future__ import annotations

import pytest

from quadkit.sql.providers.base_provider import DatabaseDriver


class _FakeConnCM:
    def __init__(self, conn):
        self.conn = conn
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        return False


class _FakePool:
    def __init__(self):
        self._initialized = True
        self.conn = object()
        self.last_cm = None

    def get_connection(self):
        self.last_cm = _FakeConnCM(self.conn)
        return self.last_cm


class _StubDriver(DatabaseDriver):
    def __init__(self, connection_pool=None):
        # Bypass heavy base init; set only attributes needed by new methods.
        self.connection_pool = connection_pool

    async def _create_connection(self):
        return None

    async def _close_connection(self, connection):
        return None

    async def _execute_query_raw(self, connection, sql, params=None):
        return []

    async def _execute_modify_raw(self, connection, sql, params=None):
        return 0

    async def _begin_transaction_raw(self, connection, isolation=None):
        return None

    async def _commit_transaction_raw(self, connection):
        return None

    async def _rollback_transaction_raw(self, connection):
        return None

    async def _get_last_insert_id(self, connection, table):
        return None


@pytest.mark.asyncio
async def test_get_primary_pool_returns_pool():
    pool = _FakePool()
    driver = _StubDriver(connection_pool=pool)
    assert await driver.get_primary_pool() is pool


@pytest.mark.asyncio
async def test_get_primary_pool_raises_when_missing():
    driver = _StubDriver(connection_pool=None)
    with pytest.raises(RuntimeError):
        await driver.get_primary_pool()


@pytest.mark.asyncio
async def test_acquire_and_release_tracks_manual_connection():
    pool = _FakePool()
    driver = _StubDriver(connection_pool=pool)
    conn = await driver.acquire()
    assert conn is pool.conn
    assert pool.last_cm.entered is True
    assert id(conn) in driver._manual_connections
    await driver.release(conn)
    assert pool.last_cm.exited is True
    assert id(conn) not in driver._manual_connections


@pytest.mark.asyncio
async def test_scoped_context_yields_connection():
    pool = _FakePool()
    driver = _StubDriver(connection_pool=pool)
    async with driver.scoped_context() as conn:
        assert conn is pool.conn
        assert pool.last_cm.entered is True
    assert pool.last_cm.exited is True


@pytest.mark.asyncio
async def test_get_scoped_connection_not_supported_by_default():
    driver = _StubDriver(connection_pool=_FakePool())
    with pytest.raises(NotImplementedError):
        await driver.get_scoped_connection()
