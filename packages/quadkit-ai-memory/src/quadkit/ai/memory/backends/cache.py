"""Cache-backed memory backend — persists entries via CacheBackendProtocol."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from quadkit.ai.memory.exceptions import MemoryStoreError
from quadkit.contracts.ai.memory import (
    MemoryEntry,
    MemoryQuery,
    MemorySearchResult,
)
from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.logging import safe_error_type
from quadkit.primitives import clock
from quadkit.serialization.backends.json import dumps_str, loads

if TYPE_CHECKING:
    from quadkit.contracts.infra.cache import CacheBackendProtocol

_KEY_PREFIX = "mem:"
_INDEX_KEY = "mem:index"


class CacheMemoryBackend:
    """Cache-backed memory with conservative legacy-key validation.

    Owner and entry IDs cannot contain colons, and ``index`` is a reserved
    owner. Existing keys keep their format; ambiguous data must be reconciled
    offline. Index and entry operations are not atomic. Fence older writers and
    independently isolate tenants; this is not a distributed security boundary.
    """

    def __init__(self, cache: CacheBackendProtocol, ttl: int = 86400 * 30) -> None:
        self._cache = cache
        self._ttl = ttl

    @staticmethod
    def _validate_owner(owner_id: str) -> None:
        # Legacy key format uses ':' as a delimiter and 'index' as a key
        # namespace. Reject ambiguous identities rather than silently moving
        # data or trying to infer the owner of an already-collided key.
        if not isinstance(owner_id, str) or ":" in owner_id or owner_id == "index":
            raise MemoryStoreError("Ambiguous cache owner identifier", store="cache")

    @staticmethod
    def _validate_entry_id(entry_id: str) -> None:
        if not isinstance(entry_id, str) or ":" in entry_id:
            raise MemoryStoreError("Ambiguous cache entry identifier", store="cache")

    def _key(self, owner_id: str, entry_id: str) -> str:
        self._validate_owner(owner_id)
        self._validate_entry_id(entry_id)
        return f"{_KEY_PREFIX}{owner_id}:{entry_id}"

    def _index_key(self, owner_id: str) -> str:
        self._validate_owner(owner_id)
        return f"{_INDEX_KEY}:{owner_id}"

    def _to_json(self, entry: MemoryEntry) -> str:
        payload = {
            "id": entry.id,
            "owner_id": entry.owner_id,
            "content": entry.content,
            "role": entry.role,
            "timestamp": entry.timestamp.isoformat(),
            "importance": entry.importance,
            "metadata": entry.metadata,
            "embedding": entry.embedding,
        }
        return dumps_str(payload)

    def _from_json(self, raw: str) -> MemoryEntry:
        data = cast("dict[str, Any]", loads(raw))
        return MemoryEntry(
            id=str(data["id"]),
            owner_id=str(data["owner_id"]),
            content=str(data["content"]),
            role=str(data["role"]),
            timestamp=datetime.fromisoformat(str(data["timestamp"])),
            importance=float(data.get("importance", 0.5)),
            metadata=cast("dict[str, Any]", data.get("metadata", {})),
            embedding=cast("list[float] | None", data.get("embedding")),
        )

    def _as_json_text(self, value: Any | None) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8")
            except UnicodeDecodeError:
                raise MemoryStoreError(
                    "Cache value was not UTF-8 text", store="cache"
                ) from None
        raise MemoryStoreError(
            "Cache value was not JSON-serializable text", store="cache"
        )

    async def _cache_get_text(self, key: str) -> str | None:
        get_result = await self._cache.get(key)
        if get_result.is_err():
            error = get_result.unwrap_err()
            raise MemoryStoreError(
                f"Cache get failed ({safe_error_type(error)})",
                store="cache",
            ) from None
        return self._as_json_text(get_result.unwrap_or(None))

    async def _cache_set_text(
        self, key: str, value: str, ttl: int | None = None
    ) -> None:
        set_result = await self._cache.set(key, value, ttl=ttl)
        if set_result.is_err():
            error = set_result.unwrap_err()
            raise MemoryStoreError(
                f"Cache set failed ({safe_error_type(error)})",
                store="cache",
            ) from None

    async def _cache_delete(self, key: str) -> None:
        delete_result = await self._cache.delete(key)
        if delete_result.is_err():
            error = delete_result.unwrap_err()
            raise MemoryStoreError(
                f"Cache delete failed ({safe_error_type(error)})",
                store="cache",
            ) from None

    async def _read_index(self, owner_id: str) -> list[str]:
        raw = await self._cache_get_text(self._index_key(owner_id))
        if raw is None:
            return []
        try:
            value = loads(raw)
        except (ValueError, TypeError):
            raise MemoryStoreError(
                "Invalid cache memory index", store="cache"
            ) from None
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise MemoryStoreError("Invalid cache memory index", store="cache")
        for item in value:
            self._validate_entry_id(item)
        return cast("list[str]", value)

    async def _read_entry(self, owner_id: str, entry_id: str) -> MemoryEntry | None:
        raw = await self._cache_get_text(self._key(owner_id, entry_id))
        if raw is None:
            return None
        try:
            payload = loads(raw)
            if (
                not isinstance(payload, dict)
                or payload.get("owner_id") != owner_id
                or payload.get("id") != entry_id
            ):
                raise MemoryStoreError("Cache memory identity mismatch", store="cache")
            return self._from_json(raw)
        except MemoryStoreError:
            raise
        except (ValueError, TypeError, KeyError, OverflowError):
            raise MemoryStoreError(
                "Invalid cache memory entry", store="cache"
            ) from None

    async def _read_entries(self, owner_id: str, ids: list[str]) -> list[MemoryEntry]:
        entries: list[MemoryEntry] = []
        for entry_id in ids:
            entry = await self._read_entry(owner_id, entry_id)
            if entry is not None:
                entries.append(entry)
        return entries

    async def store(self, entry: MemoryEntry) -> None:
        key = self._key(entry.owner_id, entry.id)
        ids = await self._read_index(entry.owner_id)
        await self._read_entry(entry.owner_id, entry.id)
        await self._cache_set_text(key, self._to_json(entry), ttl=self._ttl)
        if entry.id not in ids:
            ids.append(entry.id)
            await self._cache_set_text(self._index_key(entry.owner_id), dumps_str(ids))

    async def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]:
        ids = await self._read_index(query.owner_id)
        entries = await self._read_entries(query.owner_id, ids)

        import math

        scored: list[tuple[float, MemoryEntry]] = []
        for entry in entries:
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
            scored.append((score, entry))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            MemorySearchResult(entry=entry, score=score, source="cache")
            for score, entry in scored[: query.top_k]
        ]

    async def get_recent(self, n: int, owner_id: str) -> list[MemoryEntry]:
        ids = await self._read_index(owner_id)
        entries = await self._read_entries(owner_id, ids)
        return sorted(entries, key=lambda entry: entry.timestamp, reverse=True)[:n]

    async def delete(self, entry_id: str, owner_id: str) -> None:
        key = self._key(owner_id, entry_id)
        ids = await self._read_index(owner_id)
        await self._read_entry(owner_id, entry_id)
        await self._cache_delete(key)
        if entry_id in ids:
            remaining_ids = [item for item in ids if item != entry_id]
            await self._cache_set_text(
                self._index_key(owner_id), dumps_str(remaining_ids)
            )

    async def clear(self, owner_id: str) -> None:
        ids = await self._read_index(owner_id)
        # Check all observed entries before deleting any; this does not make the
        # subsequent operations atomic or protect against concurrent writers.
        await self._read_entries(owner_id, ids)
        for entry_id in ids:
            await self._cache_delete(self._key(owner_id, entry_id))
        await self._cache_delete(self._index_key(owner_id))

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        health_result = await self._cache.health_check(timeout=timeout)
        status = HealthStatus.HEALTHY
        if not health_result.is_healthy():
            status = HealthStatus.DEGRADED
        return HealthCheckResult(
            component="memory.cache",
            status=status,
            message=health_result.message,
            error=health_result.error,
            details={"timeout": timeout},
        )


__all__ = ["CacheMemoryBackend"]
