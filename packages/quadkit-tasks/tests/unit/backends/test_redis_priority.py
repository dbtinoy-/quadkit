"""Hermetic tests for Redis task queue script boundaries."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.tasks.backends._redis_scripts import DEQUEUE, ENQUEUE, REQUEUE
from quadkit.tasks.backends.redis import RedisTaskQueue
from quadkit.tasks.exceptions import DuplicateTaskError, TaskValidationError
from quadkit.tasks.models.job import JobProtocol


def _queue(client: Any) -> RedisTaskQueue:
    queue = RedisTaskQueue.__new__(RedisTaskQueue)
    queue.redis_url = "redis://localhost"
    queue.queue_name = "test_queue"
    queue.redis = client
    queue._hooks = None
    return queue


async def test_enqueue_invokes_atomic_script_with_original_identity() -> None:
    """Enqueue sends data and priority with all four queue keys in one script."""
    client = AsyncMock()
    client.eval.return_value = 1
    queue = _queue(client)
    job = JobProtocol(id="job", name="work", priority=5)
    assert (await queue.enqueue(job)).unwrap() == "job"
    args = client.eval.await_args.args
    assert args[:6] == (
        ENQUEUE,
        4,
        "test_queue",
        "test_queue:tasks",
        "test_queue:processing",
        "test_queue:seq",
    )
    assert args[6] == "job"
    assert args[8] == 5


@pytest.mark.parametrize("reply", [None, False, True, -1, 2, "1"])
async def test_invalid_enqueue_ack_is_not_success(reply: Any) -> None:
    """Unexpected driver responses must not become a producer receipt."""
    client = AsyncMock()
    client.eval.return_value = reply
    with pytest.raises(RuntimeError, match="enqueue acknowledgement"):
        await _queue(client).enqueue(JobProtocol(id="job", name="work"))


async def test_duplicate_rejection_does_not_emit_hook() -> None:
    """The atomic duplicate check reports a typed rejection without a success hook."""
    client = AsyncMock()
    client.eval.return_value = 0
    queue = _queue(client)
    queue._emit_action = AsyncMock()
    result = await queue.enqueue(JobProtocol(id="job", name="work"))
    assert isinstance(result.unwrap_err(), DuplicateTaskError)
    queue._emit_action.assert_not_awaited()


@pytest.mark.parametrize("priority", [-1, 256, True, 1.5, "1"])
async def test_invalid_priority_rejected_before_driver(priority: Any) -> None:
    """Out-of-range priorities cannot corrupt ordering or reach Redis."""
    client = AsyncMock()
    result = await _queue(client).enqueue(
        JobProtocol(id="job", name="work", priority=priority)
    )
    assert isinstance(result.unwrap_err(), TaskValidationError)
    client.eval.assert_not_awaited()


async def test_dequeue_validates_response_and_keeps_script_delivery_id() -> None:
    """Returned payload must match the ID selected by the atomic script."""
    from quadkit.serialization import dumps

    client = AsyncMock()
    queue = _queue(client)
    client.eval.return_value = [
        b"id",
        dumps(JobProtocol(id="id", name="work").to_dict()),
    ]
    job = await queue.dequeue()
    assert job is not None
    assert job.id == "id"
    assert client.eval.await_args.args[:2] == (DEQUEUE, 4)
    client.eval.return_value = [
        b"other",
        dumps(JobProtocol(id="id", name="work").to_dict()),
    ]
    with pytest.raises(RuntimeError, match="delivery payload"):
        await queue.dequeue()


async def test_nack_passes_original_processing_payload_for_atomic_comparison() -> None:
    """Requeue verifies the original bytes before updating the three Redis keys."""
    from quadkit.serialization import dumps

    client = AsyncMock()
    payload = dumps(JobProtocol(id="id", name="work", priority=7).to_dict())
    client.hget.return_value = payload
    client.eval.return_value = 1
    await _queue(client).nack("id")
    args = client.eval.await_args.args
    assert args[:2] == (REQUEUE, 4)
    assert args[-3:] == ("id", payload, 7)


@pytest.mark.parametrize("response", [0, 2, None, True])
async def test_ack_requires_deleted_processing_record(response: Any) -> None:
    """A missing or malformed acknowledgment is not reported as success."""
    client = AsyncMock()
    client.hdel.return_value = response
    with pytest.raises(RuntimeError, match="delivery missing"):
        await _queue(client).ack("id")


class TestRedisClientLifecycle:
    """_get_redis/close must honour the real redis-py driver contract
    (mocks hide sync-vs-async factory semantics)."""

    def test_get_redis_uses_sync_from_url_factory(self) -> None:
        """redis.asyncio.from_url is a sync factory returning the client
        directly — _get_redis must not await it (which raises TypeError
        against the real driver) and must reuse the client afterwards."""
        pytest.importorskip("redis")
        import redis.asyncio as real_redis

        import quadkit.tasks.backends.redis as mod

        sentinel = real_redis.from_url("redis://localhost:6379/0")
        created: list[str] = []

        def fake_from_url(url: str, **_kwargs: object) -> object:
            created.append(url)
            return sentinel

        q = RedisTaskQueue(redis_url="redis://localhost:6379/0", queue_name="t")
        original = mod.redis.from_url
        mod.redis.from_url = fake_from_url
        try:
            client = asyncio.run(q._get_redis())
            assert asyncio.run(q._get_redis()) is sentinel
        finally:
            mod.redis.from_url = original

        assert created == ["redis://localhost:6379/0"]
        assert client is sentinel
        asyncio.run(q.close())
