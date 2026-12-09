"""In-memory implementation of :class:`ProgressTrackerProtocol`.

Provides a single-process tracker backed by ``asyncio.Queue`` objects so that
multiple coroutines can subscribe to live progress updates for any tracked
task.  All state is held in memory and is lost on process restart — use a
cache-backed or database-backed implementation for persistence across workers.

Example:
    ```python
    from quadkit.tasks.progress import InMemoryProgressTracker

    tracker = InMemoryProgressTracker()

    async def worker(task_id: str) -> None:
        for i in range(1, 6):
            await asyncio.sleep(0.1)
            await tracker.update(task_id, i, 5, f"Step {i}/5")
        await tracker.complete(task_id, "Done")

    async def monitor(task_id: str) -> None:
        async for snap in tracker.subscribe(task_id):
            print(f"{snap.percent:.0f}% — {snap.message}")

    asyncio.gather(worker("job-1"), monitor("job-1"))
    ```
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping
from copy import deepcopy
from typing import Any, cast

from quadkit.contracts.infra.tasks.progress import (
    ProgressSnapshot,
    ProgressStatus,
    ProgressTrackerProtocol,
)
from quadkit.logging import get_logger
from quadkit.tasks.safe_errors import safe_failure_message

logger = get_logger(__name__)

# Sentinel value used to signal subscriber queues that a task has reached a
# terminal state.  Using ``object()`` avoids any accidental equality match.
_CLOSE: Any = object()

# Type alias for the per-task subscriber queue element.
_QueueItem = ProgressSnapshot | object


def _validate_task_id(task_id: str) -> None:
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a nonempty string")


def _validate_message(message: str) -> None:
    if not isinstance(message, str):
        raise TypeError("progress message must be a string")


class InMemoryProgressTracker:
    """Single-event-loop, in-memory :class:`ProgressTrackerProtocol` implementation.

    Maintains the latest :class:`ProgressSnapshot` for each tracked task and
    fans out every state change to all active subscribers via
    ``asyncio.Queue``.

    Subscriptions are kept alive until the task reaches a terminal state
    (``COMPLETE`` or ``FAILED``), at which point the iterator closes
    automatically.  Subscribers that call :meth:`subscribe` after the task has
    already finished receive the terminal snapshot once and then stop.

    Public methods support concurrent coroutines on one event loop; the tracker
    and its queues are not thread-safe or distributed.
    """

    def __init__(self) -> None:
        # Most-recent snapshot for each task_id.
        self._snapshots: dict[str, ProgressSnapshot] = {}
        # Active subscriber queues per task_id.
        self._subscribers: dict[str, list[asyncio.Queue[_QueueItem]]] = {}

    # ------------------------------------------------------------------
    # ProgressTrackerProtocol implementation
    # ------------------------------------------------------------------

    async def update(
        self,
        task_id: str,
        current: int,
        total: int,
        message: str = "",
    ) -> None:
        """Record incremental progress and broadcast to all subscribers.

        Args:
            task_id: Unique identifier for the task.
            current: Units completed so far.
            total: Total units to process (0 means unknown).
            message: Optional human-readable status line.
        """
        _validate_task_id(task_id)
        _validate_message(message)
        if (
            type(current) is not int
            or current < 0
            or type(total) is not int
            or total < 0
        ):
            raise ValueError("current and total must be nonnegative integers")
        snapshot = ProgressSnapshot(
            task_id=task_id,
            current=current,
            total=total,
            status=ProgressStatus.RUNNING,
            message=message,
        )
        await self._broadcast(task_id, snapshot, close=False)
        logger.debug(
            "tasks.progress.update",
            current=current,
            total=total,
            percent=snapshot.percent,
        )

    async def complete(
        self,
        task_id: str,
        result: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        """Mark a task as successfully completed and close all subscriptions.

        Args:
            task_id: Unique identifier for the task.
            result: Optional human-readable completion message.
            metadata: Optional JSON-safe terminal UI hints.
        """
        _validate_task_id(task_id)
        _validate_message(result)
        if metadata is not None and not isinstance(metadata, Mapping):
            raise ValueError("metadata must be a mapping or None")
        existing = self._snapshots.get(task_id)
        total = existing.total if existing is not None else 0
        snapshot = ProgressSnapshot(
            task_id=task_id,
            current=total,
            total=total,
            status=ProgressStatus.COMPLETE,
            message=result,
            metadata=deepcopy(dict(metadata or {})),
        )
        await self._broadcast(task_id, snapshot, close=True)
        logger.debug("tasks.progress.complete")

    async def fail(
        self,
        task_id: str,
        error: str,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        """Mark a task as failed and close all subscriptions.

        Args:
            task_id: Unique identifier for the task.
            error: Failure text; private details are reduced to a generic safe message.
            metadata: Optional JSON-safe terminal UI hints.
        """
        _validate_task_id(task_id)
        _validate_message(error)
        if metadata is not None and not isinstance(metadata, Mapping):
            raise ValueError("metadata must be a mapping or None")
        existing = self._snapshots.get(task_id)
        snapshot = ProgressSnapshot(
            task_id=task_id,
            current=existing.current if existing is not None else 0,
            total=existing.total if existing is not None else 0,
            status=ProgressStatus.FAILED,
            error=safe_failure_message(error),
            metadata=deepcopy(dict(metadata or {})),
        )
        await self._broadcast(task_id, snapshot, close=True)
        logger.debug("tasks.progress.fail", error_present=bool(error))

    async def get(self, task_id: str) -> ProgressSnapshot | None:
        """Return the current progress state for a task.

        Args:
            task_id: Unique identifier for the task.

        Returns:
            The most recent :class:`ProgressSnapshot`, or ``None`` if the task
            has not been seen by this tracker.
        """
        _validate_task_id(task_id)
        return deepcopy(self._snapshots.get(task_id))

    def subscribe(self, task_id: str) -> AsyncGenerator[ProgressSnapshot, None]:
        """Subscribe to live progress updates for a task.

        Returns an async generator that yields one :class:`ProgressSnapshot`
        per state change.  The generator stops automatically when the task
        reaches a terminal state.  If the task is already finished, the
        terminal snapshot is yielded once and the generator stops immediately.

        Args:
            task_id: Unique identifier for the task to observe.

        Returns:
            An async generator of :class:`ProgressSnapshot` objects.
        """
        _validate_task_id(task_id)
        return self._iter_snapshots(task_id)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _broadcast(
        self,
        task_id: str,
        snapshot: ProgressSnapshot,
        *,
        close: bool,
    ) -> None:
        """Store snapshot and push it (plus an optional sentinel) to all queues."""
        existing = self._snapshots.get(task_id)
        if existing is not None and existing.status in (
            ProgressStatus.COMPLETE,
            ProgressStatus.FAILED,
        ):
            raise ValueError("Task progress is already terminal")
        queues = self._subscribers.get(task_id, [])
        # Prepare independent copies before mutating any state. Unbounded queues
        # accept put_nowait, so no coroutine can observe a partial fan-out.
        stored = deepcopy(snapshot)
        deliveries = [(queue, deepcopy(snapshot)) for queue in queues]
        self._snapshots[task_id] = stored
        for queue, delivery in deliveries:
            queue.put_nowait(delivery)
            if close:
                queue.put_nowait(_CLOSE)

    async def _iter_snapshots(
        self,
        task_id: str,
    ) -> AsyncGenerator[ProgressSnapshot, None]:
        """Async generator that yields snapshots until terminal state."""
        # If the task is already in a terminal state, yield the cached
        # snapshot once and stop — no need to register a subscriber queue.
        existing = self._snapshots.get(task_id)
        if existing is not None and existing.status in (
            ProgressStatus.COMPLETE,
            ProgressStatus.FAILED,
        ):
            yield deepcopy(existing)
            return

        queue: asyncio.Queue[_QueueItem] = asyncio.Queue()
        self._subscribers.setdefault(task_id, []).append(queue)

        try:
            while True:
                item = await queue.get()
                if item is _CLOSE:
                    break
                # item is always a ProgressSnapshot here; the only non-snapshot
                # value placed on the queue is the _CLOSE sentinel.
                yield cast("ProgressSnapshot", item)
        finally:
            # Always clean up the subscriber entry to prevent memory leaks,
            # even if the consumer breaks out of the loop early.
            try:
                self._subscribers[task_id].remove(queue)
                if not self._subscribers[task_id]:
                    del self._subscribers[task_id]
            except (KeyError, ValueError):
                pass


# Verify protocol conformance at import time (cheap structural check).
def _assert_protocol_conformance() -> None:
    assert isinstance(InMemoryProgressTracker(), ProgressTrackerProtocol)  # noqa: S101  # import-time protocol conformance


_assert_protocol_conformance()

__all__ = ["InMemoryProgressTracker"]
