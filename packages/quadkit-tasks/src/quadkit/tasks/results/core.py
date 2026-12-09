"""Task result store for persisting and querying results.

Enables the `await task.result()` pattern by storing job results
with TTL-based expiry.

Example:
    store = InMemoryResultStore(ttl=3600)

    # Worker stores result
    await store.store("job-123", JobResult.ok(data={"user_id": 42}))

    # Client retrieves result
    result = await store.get("job-123")

    # Or wait for result with timeout
    result = await store.wait("job-456", timeout=30.0)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
import time
from typing import Any

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.logging import get_logger
from quadkit.tasks._result_validation import validate_limit, validate_ttl, validate_wait
from quadkit.tasks.models.job import JobResult

logger = get_logger(__name__)


def _snapshot_result(result: JobResult) -> JobResult:
    """Copy a result without exposing custom copy-hook exceptions to callers."""
    try:
        snapshot = deepcopy(result)
    except Exception:  # noqa: BLE001 — user-supplied deepcopy hooks are a boundary
        snapshot = None
    # Raise outside the handler so even __context__ cannot expose the original
    # exception, which may contain sensitive values from custom copy hooks.
    if not isinstance(snapshot, JobResult) or snapshot is result:
        raise TaskQueueError("Unable to snapshot task result")
    return snapshot


class ResultStore(ABC):
    """Abstract result store backend."""

    @abstractmethod
    async def store(self, job_id: str, result: JobResult) -> None:
        """Store a job result."""

    @abstractmethod
    async def get(self, job_id: str) -> JobResult | None:
        """Get a result by job ID. Returns None if not found or expired."""

    @abstractmethod
    async def delete(self, job_id: str) -> bool:
        """Delete a result. Returns True if deleted."""

    @abstractmethod
    async def wait(
        self,
        job_id: str,
        *,
        timeout: float = 30.0,
        poll_interval: float = 0.5,
    ) -> JobResult | None:
        """Wait for a result with timeout."""

    @abstractmethod
    async def cleanup_expired(self) -> int:
        """Remove expired results. Returns count removed."""

    async def get_completed(self, limit: int | None = None) -> list[JobResult]:
        """Return recently completed job results, newest first.

        Backends that can enumerate stored results should override this;
        the default implementation returns an empty list.

        Args:
            limit: Maximum number of results to return; ``None`` for all.

        Returns:
            Completed job results, newest first.
        """
        validate_limit(limit)
        return []

    async def get_failed(self, limit: int | None = None) -> list[JobResult]:
        """Return recently failed job results, newest first.

        Backends that can enumerate stored results should override this;
        the default implementation returns an empty list.

        Args:
            limit: Maximum number of results to return; ``None`` for all.

        Returns:
            Failed job results, newest first.
        """
        validate_limit(limit)
        return []


@dataclass
class _ResultEntry:
    result: JobResult
    stored_at: float
    ttl: int


@dataclass
class _Waiters:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    count: int = 0


class InMemoryResultStore(ResultStore):
    """In-memory result store with TTL-based expiry.

    Suitable for development and single-process deployments. Results are
    deep-copied on write and read; values must support safe independent
    deepcopy. Custom copy implementations may still deliberately share state.
    For production, consider a shared backend with suitable durability.
    """

    def __init__(
        self,
        *,
        ttl: int = 3600,
        max_size: int = 10000,
    ) -> None:
        validate_ttl(ttl)
        if type(max_size) is not int or max_size < 1:
            raise ValueError("max_size must be a positive integer")
        self._results: OrderedDict[str, _ResultEntry] = OrderedDict()
        self._pending: dict[str, _Waiters] = {}
        self._ttl = ttl
        self._max_size = max_size
        self._total_stored = 0

    async def store(self, job_id: str, result: JobResult) -> None:
        """Persist a job result, evicting the oldest entry when at capacity."""
        # Copy before eviction, replacement or notification: a failing custom
        # copy hook must not discard an existing result or wake its waiters.
        if not isinstance(result, JobResult) or type(result.success) is not bool:
            raise TaskQueueError("Invalid task result data")
        snapshot = _snapshot_result(result)
        if type(snapshot.success) is not bool:
            raise TaskQueueError("Invalid task result data")
        while job_id not in self._results and len(self._results) >= self._max_size:
            self._results.popitem(last=False)

        self._results[job_id] = _ResultEntry(
            result=snapshot,
            stored_at=time.monotonic(),
            ttl=self._ttl,
        )
        self._results.move_to_end(job_id)
        waiters = self._pending.pop(job_id, None)
        if waiters is not None:
            waiters.event.set()
        self._total_stored += 1

    async def get(self, job_id: str) -> JobResult | None:
        """Return the result for the given job ID, or None if absent or expired."""
        entry = self._results.get(job_id)
        if entry is None:
            return None

        # Check expiry
        if time.monotonic() - entry.stored_at >= entry.ttl:
            del self._results[job_id]
            return None

        return _snapshot_result(entry.result)

    async def delete(self, job_id: str) -> bool:
        """Remove the result for the given job ID and return True if it existed."""
        entry = self._results.get(job_id)
        if entry is None:
            return False
        alive = time.monotonic() - entry.stored_at < entry.ttl
        del self._results[job_id]
        return alive

    async def wait(
        self,
        job_id: str,
        *,
        timeout: float = 30.0,
        poll_interval: float = 0.5,
    ) -> JobResult | None:
        """Wait for a result to appear, with timeout."""
        validate_wait(timeout, poll_interval)
        # Check if already available
        existing = await self.get(job_id)
        if existing is not None:
            return existing

        waiters = self._pending.setdefault(job_id, _Waiters())
        waiters.count += 1
        try:
            await asyncio.wait_for(waiters.event.wait(), timeout=timeout)
            return await self.get(job_id)
        except TimeoutError:
            return None
        finally:
            waiters.count -= 1
            if waiters.count == 0 and self._pending.get(job_id) is waiters:
                del self._pending[job_id]

    async def cleanup_expired(self) -> int:
        """Remove all entries whose TTL has elapsed and return the count removed."""
        now = time.monotonic()
        expired_keys = [
            job_id
            for job_id, entry in self._results.items()
            if now - entry.stored_at >= entry.ttl
        ]
        for key in expired_keys:
            del self._results[key]
        return len(expired_keys)

    def get_stats(self) -> dict[str, Any]:
        """Return store statistics including size, capacity, and waiter count."""
        return {
            "stored": len(self._results),
            "max_size": self._max_size,
            "pending_waiters": len(self._pending),
            "total_stored": self._total_stored,
            "ttl": self._ttl,
        }

    async def get_completed(self, limit: int | None = None) -> list[JobResult]:
        """Return the most recently completed results, newest first.

        Args:
            limit: Maximum number of results to return; ``None`` for all.

        Returns:
            Successful stored results, newest first.
        """
        validate_limit(limit)
        if limit is not None and limit <= 0:
            return []
        now = time.monotonic()
        completed = [
            entry.result
            for entry in self._results.values()
            if now - entry.stored_at < entry.ttl and entry.result.success
        ]
        selected = completed[::-1][:limit]
        return [_snapshot_result(result) for result in selected]

    async def get_failed(self, limit: int | None = None) -> list[JobResult]:
        """Return the most recently failed results, newest first.

        Args:
            limit: Maximum number of results to return; ``None`` for all.

        Returns:
            Failed stored results, newest first.
        """
        validate_limit(limit)
        if limit is not None and limit <= 0:
            return []
        now = time.monotonic()
        failed = [
            entry.result
            for entry in self._results.values()
            if now - entry.stored_at < entry.ttl and not entry.result.success
        ]
        selected = failed[::-1][:limit]
        return [_snapshot_result(result) for result in selected]
