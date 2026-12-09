"""RabbitMQ task queue implementation

This module provides a RabbitMQ-based task queue using AMQP protocol.
Suitable for production deployments requiring high reliability and message delivery guarantees.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.result import Err, Ok, Result
from quadkit.serialization import dumps, loads
from quadkit.tasks.exceptions import TaskError, TaskValidationError
from quadkit.tasks.hooks import TaskEnqueuedHook

# Optional RabbitMQ dependency
aio_pika: Any = None
try:
    import aio_pika

    HAS_RABBITMQ = True
except ImportError:
    HAS_RABBITMQ = False

if TYPE_CHECKING:
    from quadkit.contracts.core import HookRegistryProtocol
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.payload import validate_payload_size


def _is_publish_ack(result: Any) -> bool:
    """Recognize the broker's positive publisher confirmation frame."""
    from aiormq import spec

    return isinstance(result, spec.Basic.Ack)


class RabbitMQTaskQueue(TaskQueueProtocol):
    """RabbitMQ-based task queue implementation

    Uses AMQP message queues with priority support for reliable
    message delivery and processing. Provides clustering and
    high-availability features through RabbitMQ.

    Characteristics:
    - Storage: AMQP message queues with priority support
    - Features: Message persistence, delivery guarantees, clustering
    - Use Case: Production messaging, high-throughput scenarios
    - Dependencies: aio-pika>=9.3.0

    Example:
        ```python
        queue = RabbitMQTaskQueue(
            amqp_url="amqp://localhost:5672/"
        )
        await queue.enqueue(task)
        task = await queue.dequeue()
        await queue.close()
        ```
    """

    # Class-level default so an instance built without ``__init__``
    # still carries a bound.
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES

    def __init__(
        self,
        amqp_url: str = "amqp://localhost:5672/",
        queue_name: str = "tasks",
        *,
        max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    ):
        """Initialize RabbitMQ task queue

        Args:
            amqp_url: AMQP connection URL
            queue_name: Name of the queue

        Raises:
            ImportError: If aio-pika package is not installed
        """
        if not HAS_RABBITMQ:
            raise ImportError(
                "aio-pika is required for RabbitMQ task queue. "
                "Install with: pip install quadkit-tasks[rabbitmq]",
            )

        self.amqp_url = amqp_url
        self.queue_name = queue_name
        self.max_payload_bytes = max_payload_bytes
        # Use Any for these attributes to avoid tight dependency on aio-pika's concrete types
        self.connection: Any | None = None
        self.channel: Any | None = None
        self.queue: Any | None = None
        self._connection_lock = asyncio.Lock()
        # Maps task_id → raw AMQP message for manual ack/nack
        self._in_flight: dict[str, Any] = {}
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

    async def _ensure_connection(self) -> None:
        """Ensure RabbitMQ connection is established

        Creates connection, channel, and declares queue if not already done.
        Uses robust connection for automatic reconnection.
        """
        async with self._connection_lock:
            if self.connection is not None:
                return
            connection = await aio_pika.connect_robust(self.amqp_url)
            try:
                channel = await connection.channel(
                    publisher_confirms=True, on_return_raises=True
                )
                queue = await channel.declare_queue(
                    self.queue_name,
                    durable=True,
                    arguments={"x-max-priority": 255},
                )
            except BaseException:  # noqa: BLE001 — releases partially opened resources when initialization is cancelled
                # Initialization is not published until complete; release partially
                # opened resources even when initialization is cancelled.
                with suppress(Exception):
                    await connection.close()
                raise
            self.connection, self.channel, self.queue = connection, channel, queue

    async def enqueue(self, task: JobProtocol) -> Result[str, TaskError]:  # type: ignore[override]  # protocol uses Any/TaskQueueError; Result is invariant
        """Add a task to the queue, returning Ok(task_id) or Err(TaskError) on failure.

        Publishes task as a persistent AMQP message with priority.

        Args:
            task: Task to enqueue

        Returns:
            Ok containing the enqueued task id, or Err containing a TaskError.
        """
        task_id = task.id
        if not isinstance(task_id, str) or not task_id.strip():
            return Err(TaskValidationError("Task ID must be a nonempty string"))
        task_name, priority = task.name, task.priority
        try:
            validate_payload_size(task, self.max_payload_bytes)
        except TaskValidationError as error:
            return Err(error)
        task_data: Any = dumps(task.to_dict())
        body = task_data.encode() if isinstance(task_data, str) else task_data
        await self._ensure_connection()

        assert self.channel is not None  # noqa: S101  # set by _ensure_connection
        assert self.queue is not None  # noqa: S101  # set by _ensure_connection

        # Use Any-typed constructors to avoid mypy call-arg mismatches with aio-pika stubs
        message_cls = cast("Any", aio_pika).Message
        delivery_mode_cls = getattr(aio_pika, "DeliveryMode", None)
        delivery_mode = (
            getattr(delivery_mode_cls, "PERSISTENT", None)
            if delivery_mode_cls is not None
            else None
        )

        message = message_cls(
            body=body,
            delivery_mode=delivery_mode,
            priority=min(priority, 255),  # RabbitMQ max priority is 255
        )

        confirmation = await cast("Any", self.channel).default_exchange.publish(
            message,
            routing_key=self.queue_name,
            mandatory=True,
        )
        if not _is_publish_ack(confirmation):
            raise RuntimeError("RabbitMQ publish outcome is unknown")
        await self._emit_action(
            "task.queued",
            TaskEnqueuedHook(task_name=task_name, queue_name=self.queue_name),
        )
        return Ok(task_id)

    async def dequeue(self) -> JobProtocol | None:
        """Remove and return the next task from the queue

        Consumes one message from the queue with acknowledgment.

        Returns:
            Next task or None if queue is empty
        """
        await self._ensure_connection()

        assert self.queue is not None  # noqa: S101  # set by _ensure_connection

        try:
            message = await cast("Any", self.queue).get(timeout=1)
        except Exception as exc:  # noqa: BLE001 — re-raised unless it is the QueueEmpty this call expects
            if hasattr(aio_pika, "exceptions") and isinstance(
                exc, aio_pika.exceptions.QueueEmpty
            ):
                return None
            raise
        if message is None:
            return None

        try:
            task_data = loads(message.body.decode())
            if not isinstance(task_data, dict):
                raise TypeError("Invalid task delivery payload")
            task_id = task_data.get("id")
            if not isinstance(task_id, str) or not task_id.strip():
                raise ValueError("Invalid task delivery ID")
            task = JobProtocol.from_dict(task_data)
            if task.id in self._in_flight:
                raise RuntimeError("Duplicate in-flight task ID")
        except Exception:  # noqa: BLE001 — release malformed or colliding broker delivery
            # The release is best effort and must never replace the exception
            # that explains why this delivery was refused. A nack fails when
            # the channel has closed, which is exactly when a malformed payload
            # is most likely; letting it propagate here would hide the decode
            # or collision error behind a transport error and lose the only
            # clue about what the broker actually sent.
            with suppress(Exception):
                await cast("Any", message).nack(requeue=True)
            raise
        self._in_flight[task.id] = message
        return task

    async def ack(self, task_id: str) -> None:
        """Acknowledge successful processing of a dequeued task

        Sends a ``basic_ack`` to RabbitMQ, permanently committing
        the delivery.

        Args:
            task_id: ID of the task to acknowledge
        """
        message = self._in_flight.pop(task_id, None)
        if message is None:
            raise RuntimeError("Task queue delivery missing")
        await cast("Any", message).ack()

    async def nack(self, task_id: str, requeue: bool = True) -> None:
        """Negative-acknowledge a dequeued task, optionally requeuing it

        Sends a ``basic_nack`` to RabbitMQ. If ``requeue`` is True the
        broker returns the message to the queue for retry.

        Args:
            task_id: ID of the task to negative-acknowledge
            requeue: If True, requeue the message; if False, dead-letter it
        """
        message = self._in_flight.pop(task_id, None)
        if message is None:
            raise RuntimeError("Task queue delivery missing")
        await cast("Any", message).nack(requeue=requeue)

    async def get_task_count(self) -> int:
        """Get the number of tasks in the queue

        Returns:
            Number of pending messages in the queue
        """
        await self._ensure_connection()

        assert self.channel is not None  # noqa: S101  # set by _ensure_connection

        # Declare queue passively to get info without modifying it
        queue_info = await cast("Any", self.channel).declare_queue(
            self.queue_name,
            passive=True,
        )
        return int(cast("Any", queue_info).message_count)

    async def clear(self) -> None:
        """Clear all tasks from the queue

        Purges all messages from the queue.
        """
        await self._ensure_connection()
        assert self.queue is not None  # noqa: S101  # set by _ensure_connection
        await cast("Any", self.queue).purge()

    async def close(self) -> None:
        """Close the RabbitMQ connection

        Closes channel and connection to release resources. The references
        are cleared so a later call reconnects instead of reusing the
        closed connection (a closed object is still truthy).
        """
        async with self._connection_lock:
            if self.channel:
                await cast("Any", self.channel).close()
                self.channel = None
                self._in_flight.clear()
            if self.connection:
                await cast("Any", self.connection).close()
                self.connection = None
            self.queue = None
