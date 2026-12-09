"""In-memory persistence backend — stores MemoryEntry objects in a dict."""

from __future__ import annotations

from datetime import UTC, datetime
import math

from quadkit.contracts.ai.memory import (
    MemoryEntry,
    MemoryQuery,
    MemorySearchResult,
)
from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.primitives import clock

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _seconds_since(dt: datetime) -> float:
    """Return elapsed seconds since *dt*.

    Uses the ambient clock so entry age is measured against the same clock
    the entry was written with. Reading wall-clock time here while entries
    are stamped from the ambient clock makes a frozen clock look like
    decades of elapsed time, silently expiring live entries.
    """
    return (clock.now() - dt).total_seconds()


def _score(entry: MemoryEntry, query: MemoryQuery) -> float:
    """Compute a weighted relevance score for *entry* against *query*."""
    age_s = _seconds_since(entry.timestamp)
    recency = math.exp(-age_s / 86400.0)
    relevance = 0.5
    return (
        query.recency_weight * recency
        + query.importance_weight * entry.importance
        + query.relevance_weight * relevance
    )


class InMemoryMemoryBackend:
    """MemoryStoreProtocol backed by an in-process dictionary.

    Entries are partitioned by ``owner_id`` so that every operation only
    ever touches the owning partition.
    """

    def __init__(self, ttl_seconds: int = 0) -> None:
        self._store: dict[str, dict[str, MemoryEntry]] = {}
        self._ttl_seconds = ttl_seconds

    async def store(self, entry: MemoryEntry) -> None:
        self._store.setdefault(entry.owner_id, {})[entry.id] = entry

    def _is_expired(self, entry: MemoryEntry) -> bool:
        if self._ttl_seconds <= 0:
            return False
        age_s = _seconds_since(entry.timestamp)
        return age_s > self._ttl_seconds

    async def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]:
        scored: list[tuple[float, MemoryEntry]] = []
        for entry in self._store.get(query.owner_id, {}).values():
            if self._is_expired(entry):
                continue
            score = _score(entry, query)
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
            MemorySearchResult(entry=entry, score=score, source="in_memory")
            for score, entry in scored[: query.top_k]
        ]

    async def get_recent(self, n: int, owner_id: str) -> list[MemoryEntry]:
        sorted_entries = sorted(
            (
                entry
                for entry in self._store.get(owner_id, {}).values()
                if not self._is_expired(entry)
            ),
            key=lambda entry: entry.timestamp,
            reverse=True,
        )
        return sorted_entries[:n]

    async def purge_expired(self) -> int:
        """Physically remove TTL-expired entries across all owners.

        Read paths only *filter* expired entries; without a purge the store
        grows without bound. Operators should call this periodically — there
        is deliberately no background thread in the package.

        Returns:
            Number of entries removed (0 when TTL is disabled).
        """
        if self._ttl_seconds <= 0:
            return 0
        removed = 0
        for owner_id in list(self._store):
            partition = self._store[owner_id]
            expired = [
                entry_id
                for entry_id, entry in partition.items()
                if self._is_expired(entry)
            ]
            for entry_id in expired:
                del partition[entry_id]
                removed += 1
            if not partition:
                del self._store[owner_id]
        return removed

    async def delete(self, entry_id: str, owner_id: str) -> None:
        self._store.get(owner_id, {}).pop(entry_id, None)

    async def clear(self, owner_id: str) -> None:
        self._store.pop(owner_id, None)

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return HealthCheckResult(
            component="memory.in_memory",
            status=HealthStatus.HEALTHY,
            details={
                "entries": sum(len(v) for v in self._store.values()),
                "timeout": timeout,
            },
        )

    def __len__(self) -> int:
        return sum(len(v) for v in self._store.values())


__all__ = ["InMemoryMemoryBackend"]
