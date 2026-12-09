"""Async, backend-driven Dead Letter Queue for persistent failed-task storage.

:class:`PersistentDeadLetterQueue` is the async counterpart to the
synchronous :class:`~quadkit.tasks.dlq.core.DeadLetterQueue`.  It
delegates all storage to a :class:`~quadkit.tasks.dlq.backend.DLQBackend`
so that records survive process restarts when combined with a persistent
backend such as :class:`~quadkit.tasks.dlq.backend.StateStoreDLQBackend`.

Example::

    from quadkit.tasks.dlq.backend import StateStoreDLQBackend
    from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue

    backend = StateStoreDLQBackend(state_store=redis_state_store)
    dlq = PersistentDeadLetterQueue(backend=backend)

    await dlq.add(job, error="Connection timeout", traceback="...")
    records = await dlq.list_failed(limit=20)
    job_to_retry = await dlq.retry("job-id-123")
    purged = await dlq.purge(older_than_hours=48)
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.infra.tasks import JobStatus
from quadkit.logging import get_logger
from quadkit.tasks.dlq.backend import DLQBackend, InMemoryDLQBackend
from quadkit.tasks.dlq.core import FailureRecord

if TYPE_CHECKING:
    from quadkit.tasks.models.job import JobProtocol

logger = get_logger(__name__)

__all__ = ["PersistentDeadLetterQueue"]


class PersistentDeadLetterQueue:
    """Async Dead Letter Queue backed by a pluggable :class:`DLQBackend`.

    Unlike the synchronous :class:`~quadkit.tasks.dlq.core.DeadLetterQueue`,
    all mutation methods are coroutines so that they can call through to
    async storage backends (Redis, database, etc.) without blocking the event
    loop.

    The default backend is :class:`~quadkit.tasks.dlq.backend.InMemoryDLQBackend`,
    which gives the same in-memory behaviour as the original queue.  Swap it for
    :class:`~quadkit.tasks.dlq.backend.StateStoreDLQBackend` to gain persistence.
    """

    def __init__(
        self,
        *,
        backend: DLQBackend | None = None,
        retention_hours: float = 168,  # 7 days
    ) -> None:
        """Initialise the persistent DLQ.

        Args:
            backend: Storage backend.  Defaults to :class:`InMemoryDLQBackend`.
            retention_hours: Records older than this threshold are purged by
                :meth:`purge`.  Defaults to 168 h (7 days).
        """
        self._backend: DLQBackend = (
            backend if backend is not None else InMemoryDLQBackend()
        )
        self._retention_hours = retention_hours
        self._total_added = 0
        self._total_retried = 0
        self._total_purged = 0

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    async def add(
        self,
        job: JobProtocol,
        error: str,
        traceback: str | None = None,
        **metadata: Any,
    ) -> None:
        """Add a failed job to the DLQ.

        Args:
            job: The failed job.
            error: Human-readable error message.
            traceback: Full traceback string (optional).
            **metadata: Arbitrary key-value metadata stored alongside the record.
        """
        record = FailureRecord(
            job=job,
            error=error,
            traceback=traceback,
            attempt_count=job.retry_count,
            metadata=dict(metadata),
        )
        # The backend protocol acknowledges a write only by returning None.
        outcome: Any = await cast("Any", self._backend).add(job.id, record.to_dict())
        if outcome is not None:
            raise RuntimeError("Invalid dead-letter backend acknowledgement")
        self._total_added += 1
        logger.info("persistent_dlq.job_added")

    async def remove(self, job_id: str) -> bool:
        """Permanently remove a failure from the DLQ.

        Returns:
            ``True`` if the record existed and was removed.
        """
        result = await self._backend.remove(job_id)
        if type(result) is not bool:
            raise RuntimeError(
                "Invalid dead-letter removal acknowledgement; outcome unknown"
            )
        return result

    async def clear(self) -> int:
        """Remove all failure records.

        Returns:
            Number of records cleared.
        """
        result = await self._backend.clear()
        if type(result) is not int or result < 0:
            raise RuntimeError(
                "Invalid dead-letter clear acknowledgement; outcome unknown"
            )
        return result

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    async def get(self, job_id: str) -> FailureRecord | None:
        """Retrieve a single failure record by job ID.

        Returns:
            :class:`~quadkit.tasks.dlq.core.FailureRecord` if found,
            ``None`` otherwise.
        """
        raw = await self._backend.get(job_id)
        if raw is None:
            return None
        if isinstance(raw, FailureRecord):
            return FailureRecord.from_dict(raw.to_dict())
        return FailureRecord.from_dict(raw)

    async def list_failed(
        self,
        *,
        limit: int = 50,
        job_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """List failed jobs, newest first.

        Args:
            limit: Maximum number of records to return.
            job_name: Optional job-type filter.

        Returns:
            List of serialised :class:`~quadkit.tasks.dlq.core.FailureRecord`
            dicts.
        """
        all_records = await self._backend.list_all()
        all_records = [
            FailureRecord.from_dict(record).to_dict()
            for record in reversed(all_records)
        ]
        if job_name:
            all_records = [r for r in all_records if r.get("job_name") == job_name]
        return all_records[:limit]

    # ------------------------------------------------------------------
    # Retry
    # ------------------------------------------------------------------

    async def retry(self, job_id: str) -> JobProtocol | None:
        """Remove a job from DLQ and return it prepared for re-queuing.

        Returns:
            The :class:`~quadkit.tasks.models.job.JobProtocol` with status reset to
            ``PENDING``, or ``None`` if not found.
        """
        record_data = await self._backend.get(job_id)
        if record_data is None:
            return None
        # Validate and reconstruct before removal so bad stored data is not lost.
        job = FailureRecord.from_dict(record_data).job
        if job.id != job_id:
            raise ValueError("Dead-letter record ID mismatch")
        removed = await self._backend.remove(job_id)
        if removed is False:
            return None
        if removed is not True:
            raise RuntimeError("Invalid dead-letter removal acknowledgement")
        job.status = JobStatus.PENDING
        job.retry_count = 0
        job.last_error = None
        job.started_at = None
        job.completed_at = None
        job.result = None
        self._total_retried += 1
        logger.info("persistent_dlq.job_retry_requested")
        return job

    # ------------------------------------------------------------------
    # Purge
    # ------------------------------------------------------------------

    async def purge(self, *, older_than_hours: float | None = None) -> int:
        """Purge records older than the retention threshold.

        Args:
            older_than_hours: Override the default retention period.

        Returns:
            Number of records removed.
        """
        cutoff_hours = (
            self._retention_hours if older_than_hours is None else older_than_hours
        )
        cutoff = time.time() - (cutoff_hours * 3600)
        all_records = await self._backend.list_all()
        removed = 0
        for record in all_records:
            if record.get("failed_at", float("inf")) < cutoff:
                job_id = record.get("job_id")
                if job_id:
                    outcome = await self._backend.remove(job_id)
                    if type(outcome) is not bool:
                        raise RuntimeError(
                            "Invalid dead-letter removal acknowledgement; outcome unknown"
                        )
                    if outcome:
                        removed += 1
        self._total_purged += removed
        if removed:
            logger.info("PersistentDLQ: purged %d old records", removed)
        return removed

    # ------------------------------------------------------------------
    # Metrics
    # ------------------------------------------------------------------

    def get_stats(self) -> dict[str, Any]:
        """Return DLQ statistics (excluding current size, which is async).

        Returns:
            Dict with ``total_added``, ``total_retried``, ``total_purged``.
        """
        return {
            "total_added": self._total_added,
            "total_retried": self._total_retried,
            "total_purged": self._total_purged,
        }
