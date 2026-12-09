"""Reads accept every connection result shape the contract allows.

``DatabaseMemoryBackend`` reads through ``get_scoped_connection().execute``.
The package's historic test doubles return a carrier with ``.rows``; a real
driver connection returns the raw cursor for ``SELECT`` (what sqlite hands
back through the pool wrapper), and ``QueryResult`` also carries ``.rows``.
The A4 exit-gate probe against a real sqlite file failed on the cursor
shape — reads must normalise all three instead of assuming the fake.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from quadkit.ai.memory.backends.database import DatabaseMemoryBackend, _result_rows
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery

_SELECT = (
    "SELECT id, owner_id, content, role, timestamp, importance, metadata, embedding"
    " FROM memory_entries WHERE owner_id = $1"
)


class _CursorResult:
    """Raw-cursor shape: ``description`` + ``fetchall``, no ``.rows``."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows
        self.description = [
            ("id",),
            ("owner_id",),
            ("content",),
            ("role",),
            ("timestamp",),
            ("importance",),
            ("metadata",),
            ("embedding",),
        ]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class _ListResult:
    """Structured-result shape: a plain list of dict rows."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows


def _row(entry: MemoryEntry) -> tuple[Any, ...]:
    return (
        entry.id,
        entry.owner_id,
        entry.content,
        entry.role,
        entry.timestamp.isoformat(),
        entry.importance,
        '{"session_id": "s1"}',
        None,
    )


class _ShapeProvider:
    """Provider whose execute_query returns one result shape per instance."""

    def __init__(self, shape: str, entry: MemoryEntry) -> None:
        self._shape = shape
        self._entry = entry

    async def execute_query(self, sql: str, params: list[Any] | None = None) -> Any:
        assert sql.startswith("SELECT")
        assert params is not None
        assert params[0] == self._entry.owner_id
        if self._shape == "cursor":
            return _CursorResult([_row(self._entry)])
        if self._shape == "list":
            return _ListResult([dict(_as_dict(self._entry))])
        return _FakeResult([dict(_as_dict(self._entry))])


def _as_dict(entry: MemoryEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "owner_id": entry.owner_id,
        "content": entry.content,
        "role": entry.role,
        "timestamp": entry.timestamp.isoformat(),
        "importance": entry.importance,
        "metadata": {"session_id": "s1"},
        "embedding": None,
    }


def _entry() -> MemoryEntry:
    return MemoryEntry(
        id="turn-1",
        owner_id="u1",
        content="persisted turn",
        role="user",
        timestamp=datetime(2026, 11, 19, tzinfo=UTC),
        importance=0.5,
        metadata={"session_id": "s1"},
        embedding=None,
    )


async def test_retrieve_reads_rows_carrier() -> None:
    backend = DatabaseMemoryBackend(_ShapeProvider("rows", _entry()))  # type: ignore[arg-type]
    results = await backend.retrieve(
        MemoryQuery(owner_id="u1", query="hi", filters={"session_id": "s1"})
    )
    assert [r.entry.content for r in results] == ["persisted turn"]


async def test_retrieve_reads_raw_cursor_shape() -> None:
    backend = DatabaseMemoryBackend(_ShapeProvider("cursor", _entry()))  # type: ignore[arg-type]
    results = await backend.retrieve(
        MemoryQuery(owner_id="u1", query="hi", filters={"session_id": "s1"})
    )
    assert [r.entry.content for r in results] == ["persisted turn"]
    assert [r.entry.metadata for r in results] == [{"session_id": "s1"}]


async def test_retrieve_reads_plain_dict_list() -> None:
    backend = DatabaseMemoryBackend(_ShapeProvider("list", _entry()))  # type: ignore[arg-type]
    results = await backend.retrieve(
        MemoryQuery(owner_id="u1", query="hi", filters={"session_id": "s1"})
    )
    assert [r.entry.id for r in results] == ["turn-1"]


async def test_result_rows_awaits_an_async_cursor() -> None:
    class _AsyncCursor:
        description = [("id",)]

        async def fetchall(self) -> list[tuple[Any, ...]]:
            return [("row-1",)]

    assert await _result_rows(_AsyncCursor()) == [{"id": "row-1"}]


async def test_result_rows_unknown_shape_is_empty() -> None:
    assert await _result_rows(object()) == []
