"""Physical TTL purge: expired entries are removed, not just filtered.

Read paths filter expired entries, but the rows/objects stay behind —
without a purge both backends grow without bound. ``purge_expired``
removes them (across all owners), reports the removed count, and is a
no-op when TTL is disabled. Expiry uses the ambient clock so frozen
clocks in tests behave deterministically.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from quadkit.ai.memory.backends.database import DatabaseMemoryBackend
from quadkit.ai.memory.backends.in_memory import InMemoryMemoryBackend
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery


def _entry(
    entry_id: str, owner: str = "owner-1", *, age_seconds: int = 0
) -> MemoryEntry:
    """Build a deterministic entry of a given age."""
    return MemoryEntry(
        id=entry_id,
        owner_id=owner,
        content=f"content-{entry_id}",
        role="user",
        timestamp=datetime.now(UTC) - timedelta(seconds=age_seconds),
        importance=0.5,
    )


class _FakeResult:
    """Minimal provider result double."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows


class _FakeProvider:
    """Recording provider with a real row dict behind it."""

    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}

    async def execute_query(
        self, sql: str, params: list[Any] | None = None
    ) -> _FakeResult:
        """Serve the expiry scan and owner-scoped selects."""
        if sql.startswith("SELECT id, owner_id, timestamp"):
            return _FakeResult(
                [
                    {
                        "id": row["id"],
                        "owner_id": row["owner_id"],
                        "timestamp": row["timestamp"],
                    }
                    for row in self._rows.values()
                ]
            )
        assert params is not None
        rows = [r for r in self._rows.values() if r["owner_id"] == params[0]]
        return _FakeResult(rows)

    async def execute_insert(self, table: str, data: dict[str, Any]) -> None:
        """Insert a row copy."""
        self._rows[str(data["id"])] = dict(data)

    async def execute_delete(
        self,
        table: str,
        where_clause: str,
        where_params: list[Any] | None = None,
    ) -> Any:
        """Delete by (id, owner); report affected rows like DeleteResult."""
        from types import SimpleNamespace

        assert where_clause == "id = ? AND owner_id = ?"
        assert where_params is not None
        row = self._rows.get(str(where_params[0]))
        if row and row["owner_id"] == where_params[1]:
            del self._rows[str(where_params[0])]
            return SimpleNamespace(affected_rows=1)
        return SimpleNamespace(affected_rows=0)


@pytest.mark.asyncio
async def test_in_memory_purge_removes_only_expired() -> None:
    """Expired entries are physically gone; fresh ones untouched."""
    backend = InMemoryMemoryBackend(ttl_seconds=10)
    await backend.store(_entry("fresh", age_seconds=1))
    await backend.store(_entry("stale", age_seconds=60))
    assert len(backend) == 2

    removed = await backend.purge_expired()

    assert removed == 1
    assert len(backend) == 1
    results = await backend.retrieve(MemoryQuery(owner_id="owner-1", query="x"))
    assert [r.entry.id for r in results] == ["fresh"]


@pytest.mark.asyncio
async def test_in_memory_purge_spans_owners_and_prunes_partitions() -> None:
    """All owners are swept; emptied partitions are dropped."""
    backend = InMemoryMemoryBackend(ttl_seconds=10)
    await backend.store(_entry("a-stale", owner="a", age_seconds=60))
    await backend.store(_entry("b-fresh", owner="b", age_seconds=1))

    removed = await backend.purge_expired()

    assert removed == 1
    assert len(backend) == 1
    assert await backend.get_recent(10, "a") == []


@pytest.mark.asyncio
async def test_in_memory_purge_disabled_ttl_is_noop() -> None:
    """TTL 0 means nothing ever expires — purge removes nothing."""
    backend = InMemoryMemoryBackend(ttl_seconds=0)
    await backend.store(_entry("old", age_seconds=3600))

    assert await backend.purge_expired() == 0
    assert len(backend) == 1


@pytest.mark.asyncio
async def test_database_purge_deletes_only_expired_rows() -> None:
    """Expired rows are deleted via the owner-scoped path; fresh survive."""
    provider = _FakeProvider()
    backend = DatabaseMemoryBackend(provider, ttl_seconds=10)  # type: ignore[arg-type]
    await backend.store(_entry("fresh", age_seconds=1))
    await backend.store(_entry("stale", age_seconds=60))

    removed = await backend.purge_expired()

    assert removed == 1
    assert sorted(provider._rows) == ["fresh"]
    results = await backend.retrieve(MemoryQuery(owner_id="owner-1", query="x"))
    assert [r.entry.id for r in results] == ["fresh"]


@pytest.mark.asyncio
async def test_database_purge_disabled_ttl_is_noop() -> None:
    """TTL 0 skips the scan entirely — no queries, no deletes."""
    provider = _FakeProvider()
    backend = DatabaseMemoryBackend(provider, ttl_seconds=0)  # type: ignore[arg-type]
    await backend.store(_entry("old", age_seconds=3600))

    assert await backend.purge_expired() == 0
    assert sorted(provider._rows) == ["old"]


@pytest.mark.asyncio
async def test_database_purge_respects_owner_scope_on_delete() -> None:
    """A row whose owner changed mid-purge is not deleted blindly."""
    provider = _FakeProvider()
    backend = DatabaseMemoryBackend(provider, ttl_seconds=10)  # type: ignore[arg-type]
    await backend.store(_entry("x", owner="owner-1", age_seconds=60))

    real_delete = provider.execute_delete

    async def racing_delete(
        table: str, where: str, params: list[Any] | None = None
    ) -> Any:
        # A concurrent writer reassigns the row after the scan read it.
        provider._rows["x"]["owner_id"] = "owner-2"
        return await real_delete(table, where, params)

    provider.execute_delete = racing_delete  # type: ignore[method-assign]
    removed = await backend.purge_expired()

    assert removed == 0  # scanned expired, but the scoped delete matched nothing
    assert "x" in provider._rows
