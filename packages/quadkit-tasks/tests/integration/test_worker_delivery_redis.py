"""Worker delivery settlement against a standalone Redis task queue."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks.backends.redis import RedisTaskQueue
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol


@pytest.mark.integration
@pytest.mark.parametrize("fail", [False, True])
async def test_worker_acknowledges_completed_or_dead_lettered_redis_job(
    fail: bool,
) -> None:
    """Successful and dead-lettered jobs leave Redis processing only after ack."""
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    pytest.importorskip("redis.asyncio")
    queue = RedisTaskQueue(url, queue_name=f"test-worker-{uuid4().hex}")
    dlq = PersistentDeadLetterQueue()

    async def handler() -> None:
        if fail:
            raise ValueError("private failure")

    worker = TaskWorker(
        "worker",
        queue,
        {"work": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    try:
        assert (
            await queue.enqueue(
                JobProtocol(
                    id="job", name="work", correlation_id="corr", causation_id="cause"
                )
            )
        ).is_ok()
        job = await queue.dequeue()
        assert job is not None
        assert (job.correlation_id, job.causation_id) == ("corr", "cause")
        client = await queue._get_redis()
        assert await client.hlen(f"{queue.queue_name}:processing") == 1
        await worker._process_delivery(job)
        assert await client.hlen(f"{queue.queue_name}:processing") == 0
        assert await queue.get_task_count() == 0
        record = await dlq.get("job")
        assert (record is not None) is fail
        if record is not None:
            assert (record.job.correlation_id, record.job.causation_id) == (
                "corr",
                "cause",
            )
    finally:
        await queue.clear()
        await queue.close()


@pytest.mark.integration
async def test_worker_requeues_redis_job_when_dlq_write_fails() -> None:
    """A storage failure puts the original Redis delivery back, not a DLQ-prefixed job."""
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    pytest.importorskip("redis.asyncio")
    queue = RedisTaskQueue(url, queue_name=f"test-worker-{uuid4().hex}")
    dlq = PersistentDeadLetterQueue()
    dlq.add = AsyncMock(side_effect=ConnectionError("storage failure"))

    async def handler() -> None:
        raise ValueError("failure")

    worker = TaskWorker(
        "worker",
        queue,
        {"work": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    try:
        assert (await queue.enqueue(JobProtocol(id="job", name="work"))).is_ok()
        job = await queue.dequeue()
        assert job is not None
        with pytest.raises(
            TaskQueueError, match="Dead-letter storage outcome is unknown"
        ):
            await worker._process_delivery(job)
        assert await queue.get_task_count() == 1
        retried = await queue.dequeue()
        assert retried is not None
        assert (retried.id, retried.name) == ("job", "work")
        await queue.ack("job")
    finally:
        await queue.clear()
        await queue.close()
