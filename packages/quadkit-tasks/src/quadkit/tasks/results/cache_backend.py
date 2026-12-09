"""Cache-backend-backed result store for distributed task deployments.

Uses the platform ``CacheBackendProtocol`` for storage so results can be
shared between workers using the same backend, subject to TTL and durability.

Example:
    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.tasks.results import CacheBackendResultStore

    store = CacheBackendResultStore(cache, ttl=3600)
    await store.store("job-123", result)
    retrieved = await store.get("job-123")
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from quadkit import serialization as json
from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks._cache_store import cache_call, require_bool, require_none
from quadkit.tasks._result_validation import validate_limit, validate_ttl, validate_wait
from quadkit.tasks.models.job import JobResult
from quadkit.tasks.results.core import ResultStore

if TYPE_CHECKING:
    from quadkit.contracts.infra.cache import CacheBackendProtocol

_KEY_PREFIX = "quadkit:task:result:"
_INDEX_KEY = f"{_KEY_PREFIX}__index__"
_MAX_INDEX = 10000


class CacheBackendResultStore(ResultStore):
    """Distributed result store backed by the platform ``CacheBackendProtocol``.

    Stores serialised :class:`~quadkit.tasks.models.job.JobResult` objects
    in the configured cache backend so that results are visible to all worker
    processes.  TTL-based expiry is delegated to the backend.

    Args:
        cache: Platform cache backend (Redis, Memcached, …).
        ttl: Seconds before a result entry expires.  Defaults to 3600 (1 hour).
        poll_interval: Seconds between polls in :meth:`wait`.  Defaults to 0.5.
    """

    def __init__(
        self,
        cache: CacheBackendProtocol,
        *,
        ttl: int = 3600,
        poll_interval: float = 0.5,
    ) -> None:
        validate_ttl(ttl)
        validate_wait(0, poll_interval)
        self._cache = cache
        self._ttl = ttl
        self._poll_interval = poll_interval

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _key(self, job_id: str) -> str:
        if job_id == "__index__":
            raise ValueError("Reserved task result ID")
        return f"{_KEY_PREFIX}{job_id}"

    def _serialize(self, result: JobResult) -> str:
        data = result.to_dict()
        if not isinstance(data, dict) or type(data.get("success")) is not bool:
            raise TaskQueueError("Invalid task result data")
        return json.dumps(data).decode()

    def _deserialize(self, raw: Any) -> JobResult:
        try:
            if isinstance(raw, bytes):
                raw = raw.decode()
            data = json.loads(raw)
            if not isinstance(data, dict) or type(data.get("success")) is not bool:
                raise ValueError("Invalid result status")
            return JobResult.from_dict(data)
        except (ValueError, KeyError, TypeError, OSError, AttributeError):
            raise TaskQueueError("Invalid task result data") from None

    async def _index(self) -> list[str]:
        """Read the index without turning cache failures or corruption into misses."""
        raw = await cache_call(self._cache.get(_INDEX_KEY))
        if raw is None:
            return []
        try:
            index = json.loads(raw)
            if not isinstance(index, list) or any(
                not isinstance(item, str) or item == "__index__" for item in index
            ):
                raise ValueError("Invalid index")
            return index
        except (ValueError, TypeError, OSError):
            raise TaskQueueError("Invalid task result index") from None

    async def _record_index(self, job_id: str) -> None:
        """Append *job_id* to the completion index."""
        index = await self._index()
        if job_id in index:
            index.remove(job_id)
        index.append(job_id)
        payload = json.dumps(index[-_MAX_INDEX:]).decode()
        require_none(
            await cache_call(self._cache.set(_INDEX_KEY, payload, ttl=self._ttl))
        )

    # ------------------------------------------------------------------
    # ResultStore interface
    # ------------------------------------------------------------------

    async def store(self, job_id: str, result: JobResult) -> None:
        """Persist a job result in the cache backend with TTL."""
        payload = self._serialize(result)
        require_none(
            await cache_call(self._cache.set(self._key(job_id), payload, ttl=self._ttl))
        )
        await self._record_index(job_id)

    async def get(self, job_id: str) -> JobResult | None:
        """Return the stored result, or ``None`` if absent or expired."""
        raw: Any = await cache_call(self._cache.get(self._key(job_id)))
        if raw is None:
            return None
        return self._deserialize(raw)

    async def delete(self, job_id: str) -> bool:
        """Remove the result from the cache and return ``True`` if it existed."""
        result = await cache_call(self._cache.delete(self._key(job_id)))
        return require_bool(result)

    async def get_completed(self, limit: int | None = None) -> list[JobResult]:
        """Return recently completed results, newest first.

        Args:
            limit: Maximum number of results to return; ``None`` for all.

        Returns:
            Successful results stored through this backend, newest first.
        """
        validate_limit(limit)
        if limit is not None and limit <= 0:
            return []
        completed: list[JobResult] = []
        for job_id in reversed(await self._index()):
            result = await self.get(job_id)
            if result is not None and result.success:
                completed.append(result)
                if limit is not None and len(completed) >= limit:
                    break
        return completed

    async def get_failed(self, limit: int | None = None) -> list[JobResult]:
        """Return recently failed results, newest first.

        Args:
            limit: Maximum number of results to return; ``None`` for all.

        Returns:
            Failed results stored through this backend, newest first.
        """
        validate_limit(limit)
        if limit is not None and limit <= 0:
            return []
        failed: list[JobResult] = []
        for job_id in reversed(await self._index()):
            result = await self.get(job_id)
            if result is not None and not result.success:
                failed.append(result)
                if limit is not None and len(failed) >= limit:
                    break
        return failed

    async def wait(
        self,
        job_id: str,
        *,
        timeout: float = 30.0,
        poll_interval: float | None = None,
    ) -> JobResult | None:
        """Poll the cache until the result appears or the timeout elapses."""
        interval = poll_interval if poll_interval is not None else self._poll_interval
        validate_wait(timeout, interval)
        deadline = asyncio.get_running_loop().time() + timeout

        while True:
            result = await self.get(job_id)
            if result is not None:
                return result
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(interval, remaining))

    async def cleanup_expired(self) -> int:
        """No-op: the cache backend handles TTL expiry automatically."""
        return 0
