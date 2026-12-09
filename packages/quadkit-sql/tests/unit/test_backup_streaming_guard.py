"""Streaming-backup guard: LIMIT interpolation only ever sees positive ints.

``backup_table_streaming`` interpolates ``batch_size`` into ``LIMIT``
(drivers cannot bind it on every backend). The annotation says ``int``,
but annotations are not runtime enforcement — a hostile or careless
caller could smuggle SQL through a string. The constructor-time style
check below (``type(x) is not int``) rejects strings, bools, floats,
zero, and negatives before any SQL is built.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.sql.backup.backup_manager import BackupManager


class _Conn:
    """Connection double recording executed SQL."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def fetch_all(self, sql: str) -> list[dict[str, Any]]:
        """Record the query and report no rows (stream terminates)."""
        self.queries.append(sql)
        return []


class _Pool:
    """Pool double handing out the recording connection."""

    def __init__(self) -> None:
        self.conn = _Conn()

    def get_connection(self) -> "_PoolConn":
        """Return an async context manager over the recording connection."""
        return _PoolConn(self.conn)


class _PoolConn:
    """Trivial async context manager wrapper."""

    def __init__(self, conn: _Conn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _Conn:
        """Enter the fake scope."""
        return self._conn

    async def __aexit__(self, *exc: object) -> None:
        """Exit the fake scope."""
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["1000", "1; DROP TABLE users", 0, -5, True, 10.5])
async def test_non_positive_int_batch_size_rejected(bad: Any) -> None:
    """Hostile batch sizes raise before any SQL is built."""
    pool = _Pool()
    manager = BackupManager(connection_pool=pool)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive integer"):
        [batch async for batch in manager.backup_table_streaming("users", batch_size=bad)]
    assert pool.conn.queries == []


@pytest.mark.asyncio
async def test_valid_batch_size_streams() -> None:
    """A normal int flows into LIMIT and the stream terminates cleanly."""
    pool = _Pool()
    manager = BackupManager(connection_pool=pool)  # type: ignore[arg-type]
    batches = [batch async for batch in manager.backup_table_streaming("users", batch_size=500)]
    assert batches == []
    assert pool.conn.queries == ['SELECT * FROM "users" LIMIT 500 OFFSET 0']
