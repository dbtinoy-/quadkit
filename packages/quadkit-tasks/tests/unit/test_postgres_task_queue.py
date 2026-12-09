"""Integration tests for the Postgres task queue (requires TEST_POSTGRES_DSN).

These run against a real Postgres instance through the current
provider-injected API (``PostgresTaskQueue(provider=...)``). Skipped when
``TEST_POSTGRES_DSN`` is unset or asyncpg/quadkit-sql are unavailable.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import os
from uuid import uuid4

import pytest
import pytest_asyncio

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
]

from quadkit.tasks.backends.postgres import (  # noqa: E402
    PostgresTaskConfig,
    PostgresTaskQueue,
)
from quadkit.tasks.models.job import JobProtocol  # noqa: E402

TEST_DSN = os.environ.get("TEST_POSTGRES_DSN")


@pytest_asyncio.fixture
async def pg_queue() -> AsyncIterator[PostgresTaskQueue]:
    """Provide an isolated queue table against the optional PostgreSQL DSN."""
    if not TEST_DSN:
        pytest.skip("TEST_POSTGRES_DSN not set; skipping Postgres integration tests")
    pytest.importorskip("asyncpg")
    pytest.importorskip("quadkit.sql.providers.database_service")
    from quadkit.sql.providers.database_service import DatabaseService

    provider = DatabaseService(url=TEST_DSN)
    await provider.boot()

    # Each test owns a fresh table, including across concurrent pytest runs.
    table = f"qk_tasks_test_{uuid4().hex}"
    queue = PostgresTaskQueue(
        config=PostgresTaskConfig(dsn=TEST_DSN, table=table),
        provider=provider,
    )
    try:
        yield queue
    finally:
        await provider.execute(f'DROP TABLE IF EXISTS "{table}"')  # noqa: S608 — generated identifier
        await provider.shutdown()


def _job(kwargs: dict[str, object] | None = None) -> JobProtocol:
    """Build a JobProtocol for enqueueing."""
    return JobProtocol(id="", name="test_task", kwargs=kwargs or {})


async def test_enqueue_dequeue_ack_roundtrip(pg_queue: PostgresTaskQueue) -> None:
    """Enqueue, dequeue, and ack a job end to end."""
    job = _job(kwargs={"task": "send_email", "to": "a@example.com"})
    enqueued = await pg_queue.enqueue(job)
    assert enqueued.is_ok()
    job_id = enqueued.unwrap()

    item = await pg_queue.dequeue()
    assert item is not None
    assert item.id == job_id
    assert item.name == "send_email" or item.kwargs.get("task") == "send_email"

    await pg_queue.ack(job_id)
    assert await pg_queue.get_task_count() == 0


async def test_provider_returns_queue_assigned_id(pg_queue: PostgresTaskQueue) -> None:
    """The producer ID is the same ID PostgreSQL later dequeues and acknowledges."""
    from quadkit.tasks.di.provider import TaskProvider

    original = JobProtocol(id="caller-id", name="test_task")
    provider = TaskProvider(queue=pg_queue, enable_scheduler=False)
    accepted_id = await provider.enqueue_job(original)
    assert accepted_id != original.id
    dequeued = await pg_queue.dequeue()
    assert dequeued is not None
    assert dequeued.id == accepted_id
    await pg_queue.ack(accepted_id)


async def test_decorated_receipt_uses_queue_assigned_id(
    pg_queue: PostgresTaskQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decorated producer receipt identifies the actual queued PostgreSQL job."""
    from quadkit.tasks import task
    import quadkit.tasks.decorators as decorators_module

    monkeypatch.setattr(decorators_module, "_REGISTERED_TASKS", {})

    @task(name="assigned-id-probe")
    async def probe(value: str) -> str:
        return value

    receipt = await probe.apply_async(pg_queue, value="hello")
    dequeued = await pg_queue.dequeue()
    assert dequeued is not None
    assert receipt.id == dequeued.id
    assert dequeued.kwargs == {"value": "hello"}
    await pg_queue.ack(receipt.id)


@pytest.mark.parametrize("fail", [False, True])
async def test_worker_settles_real_postgres_delivery(
    pg_queue: PostgresTaskQueue, fail: bool
) -> None:
    """Worker completion and persisted failure routing both precede queue ack."""
    from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
    from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices

    dlq = PersistentDeadLetterQueue()
    acknowledged = asyncio.Event()
    original_ack = pg_queue.ack

    async def ack(job_id: str) -> None:
        await original_ack(job_id)
        acknowledged.set()

    pg_queue.ack = ack

    async def handler() -> None:
        if fail:
            raise ValueError("private failure")

    result = await pg_queue.enqueue(
        JobProtocol(
            id="source-id", name="work", correlation_id="corr", causation_id="cause"
        )
    )
    job_id = result.unwrap()
    worker = TaskWorker(
        "worker",
        pg_queue,
        {"work": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    await worker.start()
    try:
        await asyncio.wait_for(acknowledged.wait(), timeout=5)
        assert await pg_queue.get_task_status(job_id) is None
        record = await dlq.get(job_id)
        assert (record is not None) is fail
        if record is not None:
            assert (record.job.correlation_id, record.job.causation_id) == (
                "corr",
                "cause",
            )
    finally:
        await worker.stop()


async def test_visibility_timeout_requeues_task(pg_queue: PostgresTaskQueue) -> None:
    """A stalled in-progress task is requeued after the visibility window."""
    job = _job(kwargs={"task": "retry_me"})
    assert (await pg_queue.enqueue(job)).is_ok()

    item = await pg_queue.dequeue()
    assert item is not None

    # Let the visibility window elapse, then sweep stalled tasks.
    await asyncio.sleep(1.1)
    affected = await pg_queue.requeue_stalled(1)
    assert affected >= 1

    # Another worker can now dequeue the same job.
    item2 = await pg_queue.dequeue()
    assert item2 is not None
    assert item2.id == item.id
    await pg_queue.ack(item.id)


async def test_nack_with_delay_respects_available_at(
    pg_queue: PostgresTaskQueue,
) -> None:
    """nack() delays the task's availability; it is not dequeued in the meantime."""
    job = _job(kwargs={"task": "delay_me"})
    assert (await pg_queue.enqueue(job)).is_ok()

    item = await pg_queue.dequeue()
    assert item is not None
    await pg_queue.nack(item.id)  # immediate requeue by default

    # Re-queue with a delay via the internal API (public nack takes requeue only).
    await pg_queue.dequeue()
    await pg_queue._nack(item.id, requeue=True, delay_seconds=2)

    assert await pg_queue.dequeue() is None

    await asyncio.sleep(2.1)
    item2 = await pg_queue.dequeue()
    assert item2 is not None
    assert item2.id == item.id
    await pg_queue.ack(item.id)


async def test_nack_without_requeue_marks_failed(pg_queue: PostgresTaskQueue) -> None:
    """nack(requeue=False) must NOT make the task available again."""
    job = _job(kwargs={"task": "drop_me"})
    assert (await pg_queue.enqueue(job)).is_ok()

    item = await pg_queue.dequeue()
    assert item is not None
    await pg_queue.nack(item.id, requeue=False)

    # The task is terminal, not pending.
    assert await pg_queue.dequeue() is None
    status = await pg_queue.get_task_status(item.id)
    assert status == "failed"


async def test_max_attempts_moves_task_to_failed(pg_queue: PostgresTaskQueue) -> None:
    """A stalled task past max_attempts is marked failed, not requeued."""
    pg_queue.config.max_attempts = 1

    job = _job(kwargs={"task": "will_fail"})
    assert (await pg_queue.enqueue(job)).is_ok()

    item = await pg_queue.dequeue()  # attempts -> 1
    assert item is not None
    await asyncio.sleep(1.1)
    await pg_queue.requeue_stalled(1)

    status = await pg_queue.get_task_status(item.id)
    assert status == "failed"

    # Failed tasks are not dequeued.
    assert await pg_queue.dequeue() is None


async def test_locked_oldest_task_is_skipped_by_independent_claimants(
    pg_queue: PostgresTaskQueue,
) -> None:
    """A held row lock cannot make two independent providers claim one task."""
    import asyncpg

    from quadkit.sql.providers.database_service import DatabaseService

    first_id = await pg_queue._enqueue(_job(kwargs={"task": "first"}).to_dict())
    second_id = await pg_queue._enqueue(_job(kwargs={"task": "second"}).to_dict())
    await pg_queue._execute(
        f"UPDATE {pg_queue._table} SET enqueued_at = NOW() - INTERVAL '1 minute' "
        "WHERE id = $1",
        [first_id],
    )

    second_provider = DatabaseService(url=TEST_DSN)
    await second_provider.boot()
    second_queue = PostgresTaskQueue(
        config=PostgresTaskConfig(table=pg_queue.config.table), provider=second_provider
    )
    connection = await asyncpg.connect(TEST_DSN)
    try:
        async with connection.transaction():
            locked = await connection.fetchrow(
                f"SELECT id FROM {pg_queue._table} WHERE id = $1 FOR UPDATE", first_id
            )
            assert locked is not None
            assert locked["id"] == first_id

            other_claim = await second_queue.dequeue()
            assert other_claim is not None
            assert other_claim.id == second_id
            assert await pg_queue.dequeue() is None

        released_claim = await pg_queue.dequeue()
        assert released_claim is not None
        assert released_claim.id == first_id
    finally:
        await connection.close()
        await second_queue.close()


async def test_concurrent_dequeue_returns_unique_tasks(
    pg_queue: PostgresTaskQueue,
) -> None:
    """Concurrent dequeues never hand the same task to two workers."""
    ids = []
    for i in range(5):
        job = _job(kwargs={"task": f"job_{i}"})
        assert (await pg_queue.enqueue(job)).is_ok()

    results = await asyncio.gather(*(pg_queue.dequeue() for _ in range(8)))
    dequeued = [r for r in results if r is not None]

    # No duplicates: each task is handed out at most once.
    for r in dequeued:
        assert r.id not in ids
        ids.append(r.id)
    assert len(ids) <= 5


async def test_idempotent_submitter_returns_queue_assigned_id(
    pg_queue: PostgresTaskQueue,
) -> None:
    """The submitter records the ID PostgreSQL assigns, not its input job ID."""
    from typing import Any

    from quadkit.tasks.execution.manager import (
        IdempotencyManager,
        IdempotentTaskManager,
    )

    class Store:
        def __init__(self) -> None:
            self.records: dict[str, Any] = {}

        async def get(self, key: str) -> Any:
            return self.records.get(key)

        async def set(self, key: str, value: Any, ttl: float | None = None) -> None:
            self.records[key] = value

        async def delete(self, key: str) -> None:
            self.records.pop(key, None)

        async def acquire(self, key: str, ttl: int) -> bool:
            raise NotImplementedError

    manager = IdempotentTaskManager(pg_queue, IdempotencyManager(Store()))
    submitted = await manager.submit_task("test_task", {"n": 1}, "key")
    duplicate = await manager.submit_task("test_task", {"n": 1}, "key")
    job = await pg_queue.dequeue()
    assert job is not None
    assert submitted.task_id == duplicate.task_id == job.id
    assert job.idempotency_key is None
    await pg_queue.ack(job.id)
