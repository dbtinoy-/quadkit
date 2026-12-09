"""In-memory task queue implementation

This module provides a memory-based task queue using heap for priority ordering.
Suitable for development, testing, and single-process applications.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import heapq
from itertools import count
import math
import time
from typing import TYPE_CHECKING, Any

from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.result import Err, Ok, Result
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES, DEFAULT_QUEUE_NAME
from quadkit.tasks.exceptions import DuplicateTaskError, TaskError, TaskValidationError
from quadkit.tasks.hooks import TaskEnqueuedHook
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.payload import validate_payload_size

if TYPE_CHECKING:
    from quadkit.contracts.core import HookRegistryProtocol


def _snapshot_job(task: JobProtocol) -> JobProtocol:
    """Copy a job, rejecting failed or invalid top-level copy hooks."""
    try:
        snapshot = deepcopy(task)
    except Exception:  # noqa: BLE001 — custom deepcopy hooks are a boundary
        snapshot = None
    if snapshot is None or snapshot is task or getattr(snapshot, "id", None) != task.id:
        raise TaskValidationError("Unable to snapshot queued task")
    return snapshot


def _timestamp(value: Any, field: str) -> int | float | None:
    """Normalize finite numeric timestamps without custom comparison operators."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return int.__int__(value)
    if isinstance(value, float):
        number = float.__float__(value)
        if math.isfinite(number):
            return number
    raise TaskValidationError(f"Task {field} must be a finite number or None")


def _priority(value: Any) -> int:
    """Normalize integer priorities without custom ordering or negation."""
    if isinstance(value, int) and not isinstance(value, bool):
        return int.__int__(value)
    raise TaskValidationError("Task priority must be an integer")


class MemoryTaskQueue(TaskQueueProtocol):
    """In-memory task queue implementation

    Uses Python's heapq for priority-based ordering. Tasks are stored
    in memory and will be lost on process restart. An asyncio.Lock protects
    access by coroutines on the same event loop; it is not thread-safe.

    Characteristics:
    - Storage: In-memory heap-based priority queue
    - Concurrency: asyncio.Lock for same-event-loop coroutine access
    - Persistence: No persistence (volatile)
    - Use Case: Development, testing, single-process applications
    - Limitations: No persistence, single-process only

    Example:
        ```python
        queue = MemoryTaskQueue()
        await queue.enqueue(task)
        task = await queue.dequeue()
        ```
    """

    def __init__(self, max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES) -> None:
        """Initialize memory task queue.

        Args:
            max_payload_bytes: Reject a job whose serialized payload exceeds
                this many bytes. Defaults to one mebibyte.
        """
        self.max_payload_bytes = max_payload_bytes
        self.tasks: list[tuple[int, float, int, str, JobProtocol]] = []
        self._lock = asyncio.Lock()
        self._sequence = count()
        self._active_ids: set[str] = set()
        self._in_flight: dict[str, tuple[int, float, int, str, JobProtocol]] = {}
        self._hooks: HookRegistryProtocol | None = None

    def set_hook_registry(self, hooks: HookRegistryProtocol | None) -> None:
        """Attach an optional hook registry after provider boot wiring."""
        self._hooks = hooks

    async def _emit_action(self, hook_name: str, payload: object) -> None:
        """Emit a task action hook when a registry is available."""
        hooks = getattr(self, "_hooks", None)
        if hooks is None:
            return

        await hooks.call_action(hook_name, payload=payload)

    async def enqueue(self, task: JobProtocol) -> Result[str, TaskError]:  # type: ignore[override]  # protocol uses Any/TaskQueueError; Result is invariant
        """Add a task to the queue, returning Ok(task_id) or Err(TaskError) on failure.

        Tasks are stored in a min-heap with negative priority
        to achieve max-heap behavior (highest priority first).

        Args:
            task: Task to enqueue

        Returns:
            Ok containing the enqueued task id, or Err containing a TaskError.
        """
        async with self._lock:
            task_id = task.id
            if not isinstance(task_id, str) or not task_id.strip():
                return Err(TaskValidationError("Task ID must be a nonempty string"))
            if task_id in self._active_ids:
                return Err(DuplicateTaskError("Task ID is already queued or in flight"))
            try:
                snapshot = _snapshot_job(task)
            except TaskValidationError as error:
                return Err(error)
            if snapshot.id != task_id:
                return Err(TaskValidationError("Unable to snapshot queued task"))
            # Refuse an oversized payload before it reaches the heap. The
            # memory backend holds it for the whole time it is queued.
            try:
                validate_payload_size(snapshot, self.max_payload_bytes)
            except TaskValidationError as error:
                return Err(error)
            try:
                priority = _priority(snapshot.priority)
                created_at = _timestamp(
                    getattr(snapshot, "created_at", None), "created_at"
                )
                _timestamp(getattr(snapshot, "scheduled_at", None), "scheduled_at")
            except TaskValidationError as error:
                return Err(error)
            if created_at is None:
                created_at = 0.0
            # Normalized sort keys and sequence make heap comparison total.
            heapq.heappush(
                self.tasks,
                (
                    -priority,
                    created_at,
                    next(self._sequence),
                    task_id,
                    snapshot,
                ),
            )
            self._active_ids.add(task_id)
            task_name = snapshot.name
        await self._emit_action(
            "task.queued",
            TaskEnqueuedHook(task_name=task_name, queue_name=DEFAULT_QUEUE_NAME),
        )
        return Ok(task_id)

    async def dequeue(self) -> JobProtocol | None:
        """Remove and return the next task from the queue

        Returns the highest priority task. If multiple tasks have
        the same priority, returns the oldest (FIFO).
        Respects task delay - tasks with future available_at are skipped.

        Returns:
            Next task or None if queue is empty or no tasks are available
        """
        async with self._lock:
            now = time.time()
            deferred: list[tuple[int, float, int, str, JobProtocol]] = []
            try:
                while self.tasks:
                    entry = heapq.heappop(self.tasks)
                    _, created_at, _, task_id, task = entry
                    try:
                        scheduled_at = _timestamp(
                            getattr(task, "scheduled_at", None), "scheduled_at"
                        )
                    except TaskValidationError:
                        # Direct queue access or custom copy hooks can mutate
                        # a pending job. Restore it rather than losing the entry.
                        deferred.append(entry)
                        raise
                    if scheduled_at is not None and scheduled_at > 0:
                        available_at = scheduled_at
                    else:
                        available_at = created_at
                    if available_at <= now:
                        self._in_flight[task_id] = entry
                        return task
                    deferred.append(entry)
                return None
            finally:
                for entry in deferred:
                    heapq.heappush(self.tasks, entry)

    async def ack(self, task_id: str) -> None:
        """Acknowledge successful processing of a task

        Removes the task from the in-flight tracking set.

        Args:
            task_id: ID of the task to acknowledge
        """
        async with self._lock:
            if self._in_flight.pop(task_id, None) is not None:
                self._active_ids.discard(task_id)

    async def nack(self, task_id: str, requeue: bool = True) -> None:
        """Negative-acknowledge a task, optionally requeuing it

        Removes the task from in-flight tracking. If requeue is True
        the task is pushed back onto the priority heap for retry.

        Args:
            task_id: ID of the task to negative-acknowledge
            requeue: If True, return the task to the queue for retry
        """
        async with self._lock:
            entry = self._in_flight.get(task_id)
            if entry is not None:
                if requeue:
                    # Validate and snapshot before removing in-flight tracking.
                    # This captures pre-nack changes without leaving the new
                    # pending entry aliased to the old delivery reference.
                    _timestamp(getattr(entry[4], "scheduled_at", None), "scheduled_at")
                    snapshot = _snapshot_job(entry[4])
                    _timestamp(getattr(snapshot, "scheduled_at", None), "scheduled_at")
                    try:
                        snapshot.id = task_id
                    except Exception:  # noqa: BLE001 — user-defined job setters
                        restored = False
                    else:
                        restored = snapshot.id == task_id
                    if not restored:
                        raise TaskValidationError("Unable to snapshot queued task")
                    heapq.heappush(
                        self.tasks, (entry[0], entry[1], entry[2], task_id, snapshot)
                    )
                    del self._in_flight[task_id]
                else:
                    del self._in_flight[task_id]
                    self._active_ids.discard(task_id)

    async def get_task_count(self) -> int:
        """Get the number of tasks in the queue

        Returns:
            Number of pending tasks
        """
        async with self._lock:
            return len(self.tasks)

    async def clear(self) -> None:
        """Clear all tasks from the queue"""
        async with self._lock:
            self.tasks.clear()
            self._in_flight.clear()
            self._active_ids.clear()

    async def get_job(self, job_id: str) -> JobProtocol | None:
        """Get a queued or in-flight job by ID."""
        async with self._lock:
            in_flight = self._in_flight.get(job_id)
            if in_flight is not None:
                return _snapshot_job(in_flight[4])
            for _, _, _, task_id, task in self.tasks:
                if task_id == job_id:
                    return _snapshot_job(task)
            return None

    async def delete_job(self, job_id: str) -> bool:
        """Delete a queued or in-flight job by ID."""
        async with self._lock:
            if self._in_flight.pop(job_id, None) is not None:
                self._active_ids.discard(job_id)
                return True
            for idx, (_, _, _, task_id, _) in enumerate(self.tasks):
                if task_id == job_id:
                    self.tasks.pop(idx)
                    heapq.heapify(self.tasks)
                    self._active_ids.discard(job_id)
                    return True
            return False

    async def count(self, queue_name: str, status: Any | None = None) -> int:  # noqa: ARG002
        """Count queued jobs (single-queue in-memory implementation)."""
        async with self._lock:
            return len(self.tasks)

    async def close(self) -> None:
        """Close the queue connection

        For memory queue, there are no external resources to clean up.
        """
        # Nothing to close for in-memory queue
