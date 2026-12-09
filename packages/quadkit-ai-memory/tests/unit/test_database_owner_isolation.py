"""Cross-owner isolation tests for DatabaseMemoryBackend.

Uses a test-local fake DatabaseProviderProtocol that records every CRUD
call and applies naive ``WHERE owner_id``/``LIMIT`` semantics, mirroring
the SQL the provider's CRUD API builds.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from helpers import make_entry
import pytest

from quadkit.ai.memory.backends.database import DatabaseMemoryBackend
from quadkit.contracts.ai.memory import MemoryQuery


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows


class _FakeProvider:
    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute_query(
        self, sql: str, params: list[Any] | None = None
    ) -> _FakeResult:
        self.calls.append(("query", (sql, list(params or []))))
        assert params is not None
        assert params[0] is not None
        rows = [row for row in self._rows.values() if row["owner_id"] == params[0]]
        if "LIMIT $2" in sql:
            rows.sort(key=lambda r: r["timestamp"], reverse=True)
            rows = rows[: int(params[1])]
        return _FakeResult(rows)

    async def execute_insert(self, table: str, data: dict[str, Any]) -> None:
        self.calls.append(("insert", (table, dict(data))))
        self._rows[str(data["id"])] = {
            "id": data["id"],
            "owner_id": data["owner_id"],
            "content": data["content"],
            "role": data["role"],
            "timestamp": data["timestamp"],
            "importance": data["importance"],
            "metadata": data["metadata"],
            "embedding": data["embedding"],
        }

    async def execute_delete(
        self,
        table: str,
        where_clause: str,
        where_params: list[Any] | None = None,
    ) -> None:
        params = list(where_params or [])
        self.calls.append(("delete", (table, where_clause, params)))
        if where_clause == "owner_id = ?":
            for key in [
                key for key, row in self._rows.items() if row["owner_id"] == params[0]
            ]:
                del self._rows[key]
        elif where_clause == "id = ? AND owner_id = ?":
            row = self._rows.get(params[0])
            if row and row["owner_id"] == params[1]:
                del self._rows[params[0]]


def _iso(ts: datetime) -> str:
    return ts.isoformat()


class TestDatabaseMemoryBackendOwnerIsolation:
    def setup_method(self) -> None:
        self.provider = _FakeProvider()
        self.backend = DatabaseMemoryBackend(self.provider)

    @pytest.mark.asyncio
    async def test_retrieve_scopes_sql_and_rows(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))

        results = await self.backend.retrieve(MemoryQuery(owner_id="B", query="x"))

        assert len(results) == 1
        assert results[0].entry.owner_id == "B"
        _, (insert_table, _) = self.provider.calls[0]
        assert insert_table == "memory_entries"
        select_sql, params = next(
            payload for op, payload in reversed(self.provider.calls) if op == "query"
        )
        assert "owner_id = $1" in select_sql
        assert params == ["B"]

    @pytest.mark.asyncio
    async def test_get_recent_excludes_other_owner(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))

        recent = await self.backend.get_recent(10, "A")

        assert [e.owner_id for e in recent] == ["A"]

    @pytest.mark.asyncio
    async def test_clear_targets_owner(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))

        await self.backend.clear("A")

        assert len(await self.backend.get_recent(10, "A")) == 0
        assert len(await self.backend.get_recent(10, "B")) == 1
        (table, where_clause, params) = next(
            payload for op, payload in self.provider.calls if op == "delete"
        )
        assert table == "memory_entries"
        assert where_clause == "owner_id = ?"
        assert params == ["A"]

    @pytest.mark.asyncio
    async def test_delete_carries_owner_bind(self) -> None:
        b_entry = make_entry("b1", owner_id="B")
        await self.backend.store(b_entry)

        await self.backend.delete(b_entry.id, "A")

        (table, where_clause, params) = next(
            payload for op, payload in self.provider.calls if op == "delete"
        )
        assert table == "memory_entries"
        assert where_clause == "id = ? AND owner_id = ?"
        assert params == [b_entry.id, "A"]
        assert len(await self.backend.get_recent(10, "B")) == 1

    @pytest.mark.asyncio
    async def test_metadata_filter_applies_within_owner(self) -> None:
        await self.backend.store(
            make_entry("turn", metadata={"type": "turn"}, owner_id="A")
        )
        await self.backend.store(
            make_entry("note", metadata={"type": "note"}, owner_id="A")
        )

        results = await self.backend.retrieve(
            MemoryQuery(owner_id="A", query="x", filters={"type": "turn"})
        )

        assert len(results) == 1
        assert results[0].entry.metadata["type"] == "turn"

    @pytest.mark.asyncio
    async def test_row_round_trip_preserves_owner(self) -> None:
        entry = make_entry("stored", owner_id="A")
        await self.backend.store(entry)

        results = await self.backend.retrieve(MemoryQuery(owner_id="A", query="x"))

        assert results[0].entry.owner_id == "A"
        assert results[0].entry.id == entry.id
