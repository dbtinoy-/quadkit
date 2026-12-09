"""Redis task queue implementation

This module provides a Redis-based task queue using sorted sets for priority ordering.
Suitable for production deployments with distributed workers.

Score formula (ZSET)
--------------------
Each task is stored in a sorted set with score::

    score = -(priority * _PRIORITY_SCALE) + sequence

where ``sequence`` is obtained via ``INCR {queue}:seq`` on every enqueue.

- Lower score -> selected first -> higher priority dequeued first.
- Within the same priority, a lower sequence gives FIFO ordering.

Priorities are limited to 0–255 and the sequence is capped below 10**12 to
preserve score precision and ordering. Enqueue, dequeue, and requeue use Redis
scripts; they require EVAL permissions and same-slot keys in Redis Cluster.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.result import Err, Ok, Result
from quadkit.serialization import dumps, loads
from quadkit.tasks.backends._redis_scripts import DEQUEUE, ENQUEUE, REQUEUE
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES
from quadkit.tasks.exceptions import DuplicateTaskError, TaskError, TaskValidationError
from quadkit.tasks.hooks import TaskEnqueuedHook
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.payload import validate_payload_size

if TYPE_CHECKING:
    from quadkit.contracts.core import HookRegistryProtocol

# Optional Redis dependency
redis: Any = None
try:
    import redis.asyncio as redis

    HAS_REDIS = True
except ImportError:
    HAS_REDIS = False


class RedisTaskQueue(TaskQueueProtocol):
    """Redis-based task queue implementation

    Uses a sorted set for priority ordering and hashes for pending and
    processing data. Enqueue, dequeue, and requeue use isolated scripts; Redis
    persistence and recovery depend on deployment configuration.

    Characteristics:
    - Storage: Redis sorted set and hashes
    - Processing entries are not automatically recovered
    - Use Case: Redis-backed queues with coordinated recovery
    - Dependencies: redis>=4.6.0 and Redis EVAL permission

    Storage Structure:
    - Sorted Set: {queue_name} - task IDs with priority as score
    - Hash: {queue_name}:tasks - task ID -> task data mapping

    Example:
        ```python
        queue = RedisTaskQueue(redis_url="redis://localhost:6379/0")
        await queue.enqueue(task)
        task = await queue.dequeue()
        await queue.close()
        ```
    """

    # Class-level default so an instance created without ``__init__`` (tests
    # use ``__new__`` to inject a fake, and unpickling skips it entirely) still
    # has a bound. ``__init__`` sets it from the constructor argument.
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379",
        queue_name: str = "tasks",
        *,
        max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    ):
        """Initialize Redis task queue

        Args:
            redis_url: Redis connection URL
            queue_name: Name of the queue (Redis key prefix)

        Raises:
            ImportError: If redis package is not installed
        """
        if not HAS_REDIS:
            raise ImportError(
                "redis is required for Redis task queue. "
                "Install with: pip install quadkit-tasks[redis]",
            )

        self.redis_url = redis_url
        self.queue_name = queue_name
        self.redis: redis.Redis | None = None
        self._hooks: HookRegistryProtocol | None = None
        self.max_payload_bytes = max_payload_bytes

    def set_hook_registry(self, hooks: HookRegistryProtocol | None) -> None:
        """Attach an optional hook registry after provider boot wiring."""
        self._hooks = hooks

    async def _emit_action(self, hook_name: str, payload: object) -> None:
        """Emit a task action hook when a registry is available."""
        hooks = getattr(self, "_hooks", None)
        if hooks is None:
            return

        await hooks.call_action(hook_name, payload=payload)

    async def _get_redis(self) -> redis.Redis:
        """Get or create Redis connection

        Returns:
            Redis connection instance
        """
        if not self.redis:
            # ``redis.asyncio.from_url`` is a SYNCHRONOUS factory that
            # returns the client directly — awaiting it raises TypeError
            # against the real driver (mocks hide this because
            # AsyncMock makes everything awaitable).
            self.redis = redis.from_url(self.redis_url)
        assert self.redis is not None  # noqa: S101  # assigned just above when absent
        return self.redis

    def _keys(self) -> tuple[str, str, str, str]:
        """Keys used by each script; cluster deployments must share a hash slot."""
        return (
            self.queue_name,
            f"{self.queue_name}:tasks",
            f"{self.queue_name}:processing",
            f"{self.queue_name}:seq",
        )

    @staticmethod
    def _priority(value: Any) -> bool:
        return (
            isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 255
        )

    async def enqueue(self, task: JobProtocol) -> Result[str, TaskError]:  # type: ignore[override]  # protocol Result variance
        """Atomically accept a unique ID and its payload, or reject it.

        Priority is an integer from 0 to 255. The sequence has a finite range;
        an exhausted or corrupted sequence fails closed, rather than misordering.
        """
        task_id = task.id
        if not isinstance(task_id, str) or not task_id.strip():
            return Err(TaskValidationError("Task ID must be a nonempty string"))
        if not self._priority(task.priority):
            return Err(
                TaskValidationError("Task priority must be an integer from 0 to 255")
            )
        task_name = task.name
        priority = task.priority
        try:
            validate_payload_size(task, self.max_payload_bytes)
        except TaskValidationError as error:
            return Err(error)
        data = dumps(task.to_dict())
        conn = await self._get_redis()
        result = await cast("Any", conn).eval(
            ENQUEUE, 4, *self._keys(), task_id, data, priority
        )
        if type(result) is not int or result not in (0, 1):
            raise RuntimeError("Invalid task queue enqueue acknowledgement")
        if result == 0:
            return Err(DuplicateTaskError("Task ID is already queued or in flight"))
        await self._emit_action(
            "task.queued",
            TaskEnqueuedHook(task_name=task_name, queue_name=self.queue_name),
        )
        return Ok(task_id)

    async def dequeue(self) -> JobProtocol | None:
        """Atomically move one pending record to the processing hash.

        A malformed payload remains in processing for operator investigation.
        The queue does not automatically recover abandoned processing records.
        """
        conn = await self._get_redis()
        result = await cast("Any", conn).eval(DEQUEUE, 4, *self._keys())
        if result is None:
            return None
        if not isinstance(result, (list, tuple)) or len(result) != 2:
            raise RuntimeError("Invalid task queue delivery response")
        raw_id, raw_data = result
        task_id = raw_id.decode() if isinstance(raw_id, bytes) else raw_id
        if not isinstance(task_id, str) or not task_id.strip():
            raise RuntimeError("Invalid task queue delivery ID")
        task_data = loads(raw_data)
        if not isinstance(task_data, dict) or task_data.get("id") != task_id:
            raise RuntimeError("Invalid task queue delivery payload")
        return JobProtocol.from_dict(task_data)

    async def ack(self, task_id: str) -> None:
        """Remove an in-flight entry; absence is an error, not an acknowledgement."""
        conn = await self._get_redis()
        result = await cast("Any", conn).hdel(f"{self.queue_name}:processing", task_id)
        if type(result) is not int or result != 1:
            raise RuntimeError("Task queue acknowledgement failed or delivery missing")

    async def nack(self, task_id: str, requeue: bool = True) -> None:
        """Atomically requeue the recorded delivery or discard it.

        The payload comparison prevents requeueing after a concurrent mutation,
        but delivery IDs are not fencing tokens and do not protect against ABA.
        """
        if not requeue:
            await self.ack(task_id)
            return
        conn = await self._get_redis()
        data = await cast("Any", conn).hget(f"{self.queue_name}:processing", task_id)
        if data is None:
            raise RuntimeError("Task queue delivery missing")
        parsed = loads(data)
        if (
            not isinstance(parsed, dict)
            or parsed.get("id") != task_id
            or not self._priority(parsed.get("priority"))
        ):
            raise RuntimeError("Invalid task queue delivery payload")
        result = await cast("Any", conn).eval(
            REQUEUE, 4, *self._keys(), task_id, data, parsed["priority"]
        )
        if type(result) is not int or result != 1:
            raise RuntimeError("Invalid task queue requeue acknowledgement")

    async def get_task_count(self) -> int:
        """Get the number of tasks in the queue

        Returns:
            Number of pending tasks in sorted set
        """
        redis_conn = await self._get_redis()
        zc_res = cast("Any", redis_conn).zcard(self.queue_name)
        if isinstance(zc_res, int):
            return int(zc_res)
        # mypy cannot narrow here cleanly for Awaitable[int] | int
        zc_val = await zc_res
        return int(zc_val)

    async def clear(self) -> None:
        """Clear all tasks from the queue

        Deletes the sorted set, hash storage, and sequence counter so that
        the next enqueue after a clear starts from sequence 1 again.
        """
        redis_conn = await self._get_redis()
        await redis_conn.delete(
            self.queue_name,
            f"{self.queue_name}:tasks",
            f"{self.queue_name}:processing",
            f"{self.queue_name}:seq",
        )

    async def close(self) -> None:
        """Close the Redis connection

        Releases connection pool resources.
        """
        if self.redis:
            # ``aclose`` is the current name (redis-py >= 5.0.1); fall back
            # to ``close`` for the declared minimum (redis>=5.0.0).
            closer = getattr(self.redis, "aclose", None)
            if closer is None:
                closer = self.redis.close
            await closer()
            self.redis = None
