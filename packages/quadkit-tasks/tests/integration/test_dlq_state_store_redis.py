"""Persistent dead-letter records with a real Redis state store."""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

import pytest

from quadkit.contracts.infra.tasks import JobStatus
from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.dlq.backend import StateStoreDLQBackend
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol


class _NamespacedState:
    """Isolate the backend's fixed keys from other tests and applications."""

    def __init__(self, state: Any, prefix: str) -> None:
        self.state = state
        self.prefix = prefix

    async def get(self, key: str) -> Any:
        return await self.state.get(self.prefix + key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        await self.state.set(self.prefix + key, value, ttl)

    async def delete(self, key: str) -> bool:
        return await self.state.delete(self.prefix + key)


@pytest.mark.integration
async def test_worker_failure_survives_dlq_reconstruction_and_can_be_retried() -> None:
    """A worker writes through Redis, and another DLQ instance recovers the job."""
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    redis = pytest.importorskip("redis.asyncio")
    from quadkit.cache.stores.redis_state import RedisStateStore

    client = redis.from_url(url)
    prefix = f"qk-test-dlq-{uuid4().hex}:"
    state = _NamespacedState(RedisStateStore(client=client), prefix)
    dlq = PersistentDeadLetterQueue(backend=StateStoreDLQBackend(state, ttl=60))
    queue = MemoryTaskQueue()
    job = JobProtocol(
        id="id",
        name="work",
        kwargs={"value": [1]},
        idempotency_key="key",
        correlation_id="corr",
    )

    async def fail(**_kwargs: Any) -> None:
        raise ValueError("private error")

    worker = TaskWorker(
        "worker",
        queue,
        {"work": fail},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    try:
        assert (await queue.enqueue(job)).is_ok()
        received = await queue.dequeue()
        assert received is not None
        await worker._process_delivery(received)
        assert await queue.get_task_count() == 0
        restored = PersistentDeadLetterQueue(
            backend=StateStoreDLQBackend(state, ttl=60)
        )
        records = await restored.list_failed()
        assert len(records) == 1
        assert records[0]["job_id"] == "id"
        assert "private error" not in repr(records)
        # Replacing an existing record must renew the index's expiration too.
        await client.expire(prefix + "dlq:__index__", 1)
        await restored.add(received, "Task failed (ValueError)")
        assert await client.ttl(prefix + "dlq:__index__") > 1
        retry = await restored.retry("id")
        assert retry is not None
        assert retry.status == JobStatus.PENDING
        assert retry.kwargs == {"value": [1]}
        assert retry.idempotency_key == "key"
        assert retry.correlation_id == "corr"
        assert await restored.list_failed() == []
        assert await state.delete("dlq:id") is False
    finally:
        await client.delete(prefix + "dlq:__index__", prefix + "dlq:id")
        await client.aclose()


@pytest.mark.integration
async def test_live_redis_clear_counts_existing_records_only() -> None:
    """Missing indexed records are not counted, and the index is removed last."""
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    redis = pytest.importorskip("redis.asyncio")
    from quadkit.cache.stores.redis_state import RedisStateStore

    client = redis.from_url(url)
    prefix = f"qk-test-dlq-{uuid4().hex}:"
    state = _NamespacedState(RedisStateStore(client=client), prefix)
    backend = StateStoreDLQBackend(state, ttl=60)
    try:
        await backend.add("a", {"job_id": "a"})
        await backend.add("b", {"job_id": "b"})
        assert await state.delete("dlq:a") is True
        assert await backend.clear() == 1
        assert await state.get("dlq:__index__") is None
        assert await state.get("dlq:b") is None
    finally:
        await client.delete(
            prefix + "dlq:__index__", prefix + "dlq:a", prefix + "dlq:b"
        )
        await client.aclose()
