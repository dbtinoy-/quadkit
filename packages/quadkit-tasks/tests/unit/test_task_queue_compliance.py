"""`MemoryTaskQueue` against the shared `TaskQueueCompliance`.

The repository ships `TaskQueueCompliance` and the repo rule is "for a backend ⇒
the matching compliance suite", but the only subclass in the tree was the Kafka
one, which needs a live broker. Every backend that actually runs in a test, a
development environment or an in-process deployment — memory, redis, both
postgres variants, rabbitmq — was therefore never checked against the protocol.

Redis is deliberately not covered here. Its queue is implemented as Lua
scripts driven through ``EVAL``, and `FakeRedisClient` has no script engine.
Teaching the fake to interpret the queue's Lua would mean reimplementing Redis
semantics in a fake and then asserting the fake against itself -- a green test
that proves nothing about the real server. That backend already has real
integration coverage (`tests/integration/test_redis_queue_atomic_delivery.py`,
`test_redis_lease_queue.py`, `test_worker_delivery_redis.py`) which runs against
an actual Redis.

`test_enqueue_returns_task_id` in the suite explicitly tolerates either
``Result`` or a plain id, which is itself a symptom the suite does not pin: the
protocol says the answer is a ``Result``. Rather than leave that open, the
classes below additionally assert the shape the protocol declares.
"""

from __future__ import annotations

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.testing.compliance import TaskQueueCompliance


class TestMemoryTaskQueueCompliance(TaskQueueCompliance):
    """Verify MemoryTaskQueue satisfies TaskQueueProtocol."""

    async def create_queue(self) -> object:
        """A fresh, empty queue per test."""
        return MemoryTaskQueue()


class TestMemoryTaskQueueEnqueueShape:
    """`enqueue` answers the shape the protocol declares.

    `TaskQueueProtocol` declares ``Result[str, TaskQueueError]``. The compliance
    suite tolerates a plain id, so a backend that stopped returning a Result
    would still pass the suite -- and every caller that reads ``.is_err()``
    would start raising `AttributeError`. That is the same class of drift the
    cache review found in memcached, so it is pinned here rather than trusted.
    """

    async def test_enqueue_returns_result(self) -> None:
        """The id comes back inside an Ok, not bare."""
        queue = MemoryTaskQueue()
        result = await queue.enqueue(_job("shape-1"))
        assert hasattr(result, "is_ok"), (
            f"enqueue returned {type(result).__name__}; the protocol promises Result"
        )
        assert result.is_ok()
        assert result.unwrap() == "shape-1"
        await queue.close()

    async def test_dequeue_then_ack_clears_the_inflight_set(self) -> None:
        """Acked work is not redelivered, which is the at-most-once half."""
        queue = MemoryTaskQueue()
        await queue.enqueue(_job("once"))
        first = await queue.dequeue()
        assert first is not None
        await queue.ack(first.id)
        assert await queue.dequeue() is None, "acked work was delivered again"
        await queue.close()

    async def test_nack_requeue_delivers_again(self) -> None:
        """Nack-with-requeue is the at-least-once half."""
        queue = MemoryTaskQueue()
        await queue.enqueue(_job("retry"))
        first = await queue.dequeue()
        assert first is not None
        await queue.nack(first.id, requeue=True)
        second = await queue.dequeue()
        assert second is not None, "requeued work was lost"
        assert second.id == "retry"
        await queue.close()


def _job(task_id: str) -> object:
    """A job object that satisfies the queue's validation.

    Reuses the compliance suite's own factory rather than a looser local one:
    ``MemoryTaskQueue.enqueue`` rejects a job whose ``created_at`` is not a
    finite number or ``None``, and a bare ``MagicMock`` fails that check (its
    attribute is a Mock, not a float). Building the fixture the same way the
    suite does keeps these tests about the protocol shape and not about
    constructing a job.
    """
    from quadkit.testing.compliance.task_queue import _make_job

    return _make_job(task_id)
