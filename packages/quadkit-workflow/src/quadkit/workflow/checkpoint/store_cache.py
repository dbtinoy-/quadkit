"""Cache-backed content-addressed checkpoint store.

Wraps ``CacheBackendProtocol`` from ``quadkit-cache`` to persist
content-addressed checkpoint entries with optional TTL.
"""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any

from quadkit.contracts.infra.cache.protocols import CacheBackendProtocol
from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.result import Ok
from quadkit.serialization import dumps, loads

__all__ = ["CacheContentCheckpointStore", "ContentCheckpointCacheError"]


class ContentCheckpointCacheError(RuntimeError):
    """A cache checkpoint operation failed or returned an invalid result."""


async def _cache_call(operation: Awaitable[Any]) -> Any:
    try:
        result = await operation
        if not isinstance(result, Ok):
            raise TypeError("invalid cache response")
        return result.unwrap()
    except Exception:  # noqa: BLE001 — backend exceptions and results may contain private data
        raise ContentCheckpointCacheError("Cache checkpoint operation failed") from None


def _entry_to_dict(entry: ContentCheckpointEntry) -> dict[str, Any]:
    d = asdict(entry)
    d["completed_at"] = entry.completed_at.isoformat()
    return d


def _entry_from_dict(data: dict[str, Any]) -> ContentCheckpointEntry:
    data = dict(data)
    data["completed_at"] = datetime.fromisoformat(data["completed_at"])
    return ContentCheckpointEntry(**data)


class CacheContentCheckpointStore:
    """Content-addressed checkpoint store backed by a cache backend.

    Entries are JSON-serialized and stored with the checkpoint key string
    as the cache key. ``list_by_stage`` is not supported (cache backends
    lack prefix scanning).
    """

    def __init__(
        self,
        cache: CacheBackendProtocol,
        default_ttl: int | None = 86400,
    ) -> None:
        self._cache = cache
        self._default_ttl = default_ttl

    async def get(self, key: ContentCheckpointKey) -> ContentCheckpointEntry | None:
        raw = await _cache_call(self._cache.get(key.as_str()))
        if raw is None:
            return None
        try:
            if not isinstance(raw, (bytes, str)):
                raise TypeError("invalid checkpoint encoding")
            data = loads(raw)
            if not isinstance(data, dict):
                raise TypeError("invalid checkpoint data")
            if (
                data.get("format") != "content-checkpoint-v2"
                or data.get("key") != key.as_str()
            ):
                raise ValueError("invalid checkpoint identity")
            payload = data.get("entry")
            if not isinstance(payload, dict):
                raise TypeError("invalid checkpoint entry")
            entry = _entry_from_dict(payload)
            if (
                not isinstance(entry.stage_handler_version, str)
                or type(entry.output_size_bytes) is not int
                or entry.output_size_bytes < 0
                or not isinstance(entry.metadata, dict)
                or not isinstance(entry.output_blob_ref, (str, type(None)))
            ):
                raise TypeError("invalid checkpoint fields")
            return entry
        except Exception:  # noqa: BLE001 — corrupt checkpoint content can contain private data
            raise ContentCheckpointCacheError("Invalid cached checkpoint") from None

    async def set(
        self, key: ContentCheckpointKey, entry: ContentCheckpointEntry
    ) -> None:
        try:
            data = dumps(
                {
                    "format": "content-checkpoint-v2",
                    "key": key.as_str(),
                    "entry": _entry_to_dict(entry),
                }
            ).decode("utf-8")
        except Exception:  # noqa: BLE001 — serialization may expose private values
            raise ContentCheckpointCacheError("Could not encode checkpoint") from None
        result = await _cache_call(
            self._cache.set(key.as_str(), data, ttl=self._default_ttl)
        )
        if result is not None:
            raise ContentCheckpointCacheError(
                "Invalid cache checkpoint write acknowledgement"
            )

    async def evict(self, key: ContentCheckpointKey) -> None:
        result = await _cache_call(self._cache.delete(key.as_str()))
        if type(result) is not bool:
            raise ContentCheckpointCacheError(
                "Invalid cache checkpoint delete acknowledgement"
            )

    async def list_by_stage(
        self,
        stage_id: str,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> Sequence[ContentCheckpointKey]:
        raise NotImplementedError("Cache checkpoint listing is not supported")
