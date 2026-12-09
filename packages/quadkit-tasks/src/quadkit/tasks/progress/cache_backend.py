"""Cache-backend-backed progress store for distributed task deployments.

Uses the platform ``CacheBackendProtocol`` so progress state can be shared
between workers using the same backend, subject to its TTL and durability.

Example:
    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.tasks.progress import CacheBackendProgressStore

    store = CacheBackendProgressStore(cache, ttl=3600)
    await store.save(info)
    progress = await store.get("job-123")
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from quadkit import serialization as json
from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks._cache_store import cache_call, require_bool, require_none
from quadkit.tasks._result_validation import validate_ttl
from quadkit.tasks.progress.core import ProgressInfo, ProgressStore

if TYPE_CHECKING:
    from quadkit.contracts.infra.cache import CacheBackendProtocol

_KEY_PREFIX = "quadkit:task:progress:"


def _validate_progress(data: Any) -> None:
    """Validate fields used by progress consumers, not arbitrary metadata."""
    if not isinstance(data, dict):
        raise TaskQueueError("Invalid task progress data")
    if not isinstance(data.get("job_id"), str) or not isinstance(
        data.get("message", ""), str
    ):
        raise TaskQueueError("Invalid task progress data")
    if any(type(data.get(name, 0)) is not int for name in ("current", "total")):
        raise TaskQueueError("Invalid task progress data")
    if not isinstance(data.get("metadata", {}), dict):
        raise TaskQueueError("Invalid task progress data")
    for name in (
        "percentage",
        "started_at",
        "updated_at",
        "estimated_remaining_seconds",
    ):
        value = data.get(name, None if name == "estimated_remaining_seconds" else 0.0)
        if value is None and name == "estimated_remaining_seconds":
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TaskQueueError("Invalid task progress data")
        try:
            if not math.isfinite(value):
                raise TaskQueueError("Invalid task progress data")
        except OverflowError:
            raise TaskQueueError("Invalid task progress data") from None


class CacheBackendProgressStore(ProgressStore):
    """Distributed progress store backed by the platform ``CacheBackendProtocol``.

    Stores serialised :class:`~quadkit.tasks.progress.core.ProgressInfo`
    objects in the configured cache backend so that progress is visible to
    all worker processes. TTL-based expiry is delegated to the backend.

    Args:
        cache: Platform cache backend (Redis, Memcached, …).
        ttl: Seconds before a progress entry expires. Defaults to 3600 (1 hour).
    """

    def __init__(self, cache: CacheBackendProtocol, *, ttl: int = 3600) -> None:
        validate_ttl(ttl)
        self._cache = cache
        self._ttl = ttl

    def _key(self, job_id: str) -> str:
        return f"{_KEY_PREFIX}{job_id}"

    def _serialize(self, info: ProgressInfo) -> str:
        data = {
            "job_id": info.job_id,
            "current": info.current,
            "total": info.total,
            "percentage": info.percentage,
            "message": info.message,
            "started_at": info.started_at,
            "updated_at": info.updated_at,
            "estimated_remaining_seconds": info.estimated_remaining_seconds,
            "metadata": info.metadata,
        }
        _validate_progress(data)
        return json.dumps_str(data)

    def _deserialize(self, data: Any) -> ProgressInfo | None:
        if data is None:
            return None
        try:
            if isinstance(data, bytes):
                data = data.decode()
            d = json.loads(data) if isinstance(data, str) else data
            _validate_progress(d)
            return ProgressInfo(
                job_id=d["job_id"],
                current=d.get("current", 0),
                total=d.get("total", 0),
                percentage=d.get("percentage", 0.0),
                message=d.get("message", ""),
                started_at=d.get("started_at", 0.0),
                updated_at=d.get("updated_at", 0.0),
                estimated_remaining_seconds=d.get("estimated_remaining_seconds"),
                metadata=d.get("metadata", {}),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            raise TaskQueueError("Invalid task progress data") from None

    async def save(self, info: ProgressInfo) -> None:
        """Persist a ProgressInfo entry to the cache backend.

        Args:
            info: Progress state to save.
        """
        require_none(
            await cache_call(
                self._cache.set(
                    self._key(info.job_id), self._serialize(info), ttl=self._ttl
                )
            )
        )

    async def get(self, job_id: str) -> ProgressInfo | None:
        """Return the ProgressInfo for the given job ID, or None if not found.

        Args:
            job_id: Unique identifier for the job.
        """
        raw = await cache_call(self._cache.get(self._key(job_id)))
        info = self._deserialize(raw)
        if info is not None and info.job_id != job_id:
            raise TaskQueueError("Invalid task progress data")
        return info

    async def delete(self, job_id: str) -> None:
        """Remove the progress entry for the given job ID.

        Args:
            job_id: Unique identifier for the job.
        """
        require_bool(await cache_call(self._cache.delete(self._key(job_id))))

    async def list_active(self) -> list[ProgressInfo]:
        """Raise because the cache protocol cannot enumerate progress records."""
        raise NotImplementedError("Active progress enumeration is not supported")


__all__ = ["CacheBackendProgressStore"]
