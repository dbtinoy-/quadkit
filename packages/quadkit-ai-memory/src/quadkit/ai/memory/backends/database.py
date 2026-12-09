"""Database-backed memory backend — persists entries via DatabaseProviderProtocol."""

from __future__ import annotations

from datetime import UTC, datetime
import math
from typing import TYPE_CHECKING, Any, cast

from quadkit.ai.memory.exceptions import MemoryStoreError
from quadkit.contracts.ai.memory import (
    MemoryEntry,
    MemoryQuery,
    MemorySearchResult,
)
from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.primitives import clock
from quadkit.serialization.backends.json import loads

if TYPE_CHECKING:
    from quadkit.contracts.data import DatabaseProviderProtocol

_SELECT_ALL = (
    "SELECT id, owner_id, content, role, timestamp, importance, metadata, embedding"
    " FROM memory_entries WHERE owner_id = $1"
)
_RECENT = f"{_SELECT_ALL} ORDER BY timestamp DESC LIMIT $2"
_SELECT_EXPIRY = "SELECT id, owner_id, timestamp FROM memory_entries"
_TABLE = "memory_entries"
_DELETE_BY_ID_OWNER = "id = ? AND owner_id = ?"


def _normalise_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise ValueError(f"Unsupported timestamp value type: {type(value).__name__}")


def _row_to_entry(row: dict[str, Any]) -> MemoryEntry:
    metadata_raw = row.get("metadata") or {}
    metadata: dict[str, Any]
    if isinstance(metadata_raw, str):
        metadata = cast("dict[str, Any]", loads(metadata_raw))
    else:
        metadata = cast("dict[str, Any]", metadata_raw)

    embedding_raw = row.get("embedding")
    embedding = cast(
        "list[float] | None", list(embedding_raw) if embedding_raw else None
    )

    return MemoryEntry(
        id=str(row["id"]),
        owner_id=str(row["owner_id"]),
        content=str(row["content"]),
        role=str(row["role"]),
        timestamp=_normalise_timestamp(row["timestamp"]),
        importance=float(row.get("importance", 0.5)),
        metadata=metadata,
        embedding=embedding,
    )


async def _result_rows(result: Any) -> list[dict[str, Any]]:
    """Normalise a connection ``execute`` result to ``list[dict]`` rows.

    The package's test doubles return a ``.rows`` carrier; a real driver
    connection returns the raw cursor for ``SELECT`` (sqlite's aiosqlite
    cursor, whose ``fetchall`` is awaitable) or a structured
    ``QueryResult``. All three describe the same rows, so reads accept
    every shape instead of assuming the fake — the A4 exit-gate probe
    against a real sqlite file surfaced the cursor path.
    """
    rows = getattr(result, "rows", None)
    if rows is not None:
        return list(rows)
    description = getattr(result, "description", None)
    fetchall = getattr(result, "fetchall", None)
    if description is not None and callable(fetchall):
        names = [column[0] for column in description]
        fetched = fetchall()
        if hasattr(fetched, "__await__"):
            fetched = await fetched
        return [dict(zip(names, row, strict=True)) for row in fetched]
    if isinstance(result, list):
        return list(result)
    return []


class DatabaseMemoryBackend:
    """MemoryStoreProtocol backed by an SQL database."""

    def __init__(
        self, provider: DatabaseProviderProtocol, ttl_seconds: int = 0
    ) -> None:
        self._provider = provider
        self._ttl_seconds = ttl_seconds

    async def store(self, entry: MemoryEntry) -> None:
        # The provider's CRUD API is the sanctioned write path: it
        # serialises JSON-shaped values and commits (the raw scoped-
        # connection execute the package's fakes once mirrored left the
        # row uncommitted — the A4 sqlite gate caught that).
        await self._provider.execute_insert(
            _TABLE,
            {
                "id": entry.id,
                "owner_id": entry.owner_id,
                "content": entry.content,
                "role": entry.role,
                "timestamp": entry.timestamp.isoformat(),
                "importance": entry.importance,
                "metadata": dict(entry.metadata),
                "embedding": list(entry.embedding) if entry.embedding else None,
            },
        )

    def _is_expired(self, entry: MemoryEntry) -> bool:
        if self._ttl_seconds <= 0:
            return False
        age_s = (clock.now() - entry.timestamp).total_seconds()
        return age_s > self._ttl_seconds

    async def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]:
        query_result = await self._provider.execute_query(_SELECT_ALL, [query.owner_id])
        entries = [_row_to_entry(row) for row in await _result_rows(query_result)]
        scored: list[tuple[float, MemoryEntry]] = []
        for entry in entries:
            if self._is_expired(entry):
                continue
            age_seconds = (clock.now() - entry.timestamp).total_seconds()
            recency = math.exp(-age_seconds / 86400.0)
            score = (
                query.recency_weight * recency
                + query.importance_weight * entry.importance
                + query.relevance_weight * 0.5
            )
            if score < query.min_relevance:
                continue
            if query.time_range:
                start, end = query.time_range
                if not (start <= entry.timestamp <= end):
                    continue
            if query.filters and not all(
                entry.metadata.get(key) == value for key, value in query.filters.items()
            ):
                continue
            scored.append((score, entry))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            MemorySearchResult(entry=entry, score=score, source="database")
            for score, entry in scored[: query.top_k]
        ]

    async def get_recent(self, n: int, owner_id: str) -> list[MemoryEntry]:
        query_result = await self._provider.execute_query(_RECENT, [owner_id, n])
        entries = [_row_to_entry(row) for row in await _result_rows(query_result)]
        return [entry for entry in entries if not self._is_expired(entry)]

    async def purge_expired(self) -> int:
        """Physically delete TTL-expired rows across all owners.

        Expiry is evaluated in Python with the same ambient-clock
        comparison as :meth:`_is_expired` (consistent by construction, and
        dialect-agnostic — no timestamp SQL predicates). Deletion reuses the
        owner-scoped :meth:`delete` path. Operators should call this
        periodically; the package runs no background jobs.

        Returns:
            Number of rows actually deleted (0 when TTL is disabled). The
            count comes from the driver's affected-rows, not the scan: a row
            that changed owner between scan and delete is not counted.
        """
        if self._ttl_seconds <= 0:
            return 0
        query_result = await self._provider.execute_query(_SELECT_EXPIRY, [])
        removed = 0
        for row in await _result_rows(query_result):
            timestamp = _normalise_timestamp(row["timestamp"])
            age_s = (clock.now() - timestamp).total_seconds()
            if age_s <= self._ttl_seconds:
                continue
            deleted = await self._provider.execute_delete(
                _TABLE, _DELETE_BY_ID_OWNER, [str(row["id"]), str(row["owner_id"])]
            )
            affected = getattr(deleted, "affected_rows", None)
            if type(affected) is not int or affected < 0:
                raise MemoryStoreError("purge_expired got an invalid delete count")
            removed += affected
        return removed

    async def delete(self, entry_id: str, owner_id: str) -> None:
        await self._provider.execute_delete(
            _TABLE, _DELETE_BY_ID_OWNER, [entry_id, owner_id]
        )

    async def clear(self, owner_id: str) -> None:
        await self._provider.execute_delete(_TABLE, "owner_id = ?", [owner_id])

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        provider_result = await self._provider.health_check(timeout=timeout)
        status = (
            HealthStatus.HEALTHY
            if provider_result.is_healthy()
            else HealthStatus.DEGRADED
        )
        return HealthCheckResult(
            component="memory.database",
            status=status,
            message=provider_result.message,
            error=provider_result.error,
            details={"timeout": timeout},
        )


__all__ = ["DatabaseMemoryBackend"]
