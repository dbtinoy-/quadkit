"""Dead-letter retry and storage correctness regressions."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.infra.tasks import JobStatus
from quadkit.tasks.dlq.backend import InMemoryDLQBackend, StateStoreDLQBackend
from quadkit.tasks.dlq.core import DeadLetterQueue
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.models.job import JobProtocol


class _Store:
    """Controllable TTL state store for backend tests."""

    def __init__(self) -> None:
        self.now = 0
        self.values: dict[str, tuple[Any, int | None]] = {}

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.values[key] = (value, None if ttl is None else self.now + ttl)

    async def get(self, key: str) -> Any:
        value = self.values.get(key)
        if value is None or (value[1] is not None and value[1] <= self.now):
            return None
        return value[0]

    async def delete(self, key: str) -> bool:
        if await self.get(key) is None:
            return False
        del self.values[key]
        return True


async def test_retry_returns_pending_job_with_delivery_metadata() -> None:
    """Retry returns pending job with delivery metadata."""
    backend = InMemoryDLQBackend()
    dlq = PersistentDeadLetterQueue(backend=backend)
    job = JobProtocol(
        id="id",
        name="work",
        args=([1],),
        kwargs={"a": [2]},
        priority=4,
        max_retries=9,
        timeout=7,
        depends_on=["dep"],
        idempotency_key="key",
        correlation_id="corr",
        causation_id="cause",
        created_at=10,
        scheduled_at=11,
        cron_expression="* * * * *",
        retry_count=3,
        status=JobStatus.FAILED,
    )
    await dlq.add(job, "private error")
    job.args[0].append(8)
    job.kwargs["a"].append(8)
    item = await dlq.get("id")
    assert item is not None
    item.job.kwargs["a"].append(9)
    retry = await dlq.retry("id")
    assert retry is not None
    assert retry.args == ([1],)
    assert retry.kwargs == {"a": [2]}
    assert (retry.id, retry.name, retry.priority, retry.max_retries, retry.timeout) == (
        "id",
        "work",
        4,
        9,
        7,
    )
    assert retry.depends_on == ["dep"]
    assert (retry.idempotency_key, retry.correlation_id, retry.causation_id) == (
        "key",
        "corr",
        "cause",
    )
    assert (retry.created_at, retry.scheduled_at, retry.cron_expression) == (
        10,
        11,
        "* * * * *",
    )
    assert retry.status == JobStatus.PENDING
    assert retry.retry_count == 0
    assert await dlq.get("id") is None
    assert await dlq.retry("id") is None
    assert dlq.get_stats()["total_retried"] == 1


async def test_invalid_record_is_not_removed_by_retry() -> None:
    """Invalid record is not removed by retry."""
    backend = InMemoryDLQBackend()
    await backend.add("id", {"job_id": "id"})
    dlq = PersistentDeadLetterQueue(backend=backend)
    with pytest.raises(KeyError):
        await dlq.retry("id")
    assert await backend.get("id") == {"job_id": "id"}
    assert dlq.get_stats()["total_retried"] == 0


@pytest.mark.parametrize("removed", [False, None, 1])
async def test_retry_does_not_report_success_without_true_removal(removed: Any) -> None:
    """Retry does not report success without true removal."""
    backend = InMemoryDLQBackend()
    dlq = PersistentDeadLetterQueue(backend=backend)
    await dlq.add(JobProtocol(id="id", name="work"), "error")
    backend.remove = AsyncMock(return_value=removed)
    if removed is False:
        assert await dlq.retry("id") is None
    else:
        with pytest.raises(RuntimeError, match="removal acknowledgement"):
            await dlq.retry("id")
    assert dlq.get_stats()["total_retried"] == 0
    assert await backend.get("id") is not None


async def test_reserved_index_id_does_not_destroy_other_records() -> None:
    """Reserved index id does not destroy other records."""
    store = _Store()
    backend = StateStoreDLQBackend(store, ttl=10)
    await backend.add("id", {"value": 1})
    with pytest.raises(ValueError, match="Reserved"):
        await backend.add("__index__", {"value": 2})
    assert await backend.list_all() == [{"value": 1}]
    with pytest.raises(ValueError, match="Reserved"):
        await backend.remove("__index__")
    assert await backend.get("id") == {"value": 1}


async def test_rewriting_existing_record_refreshes_index_ttl() -> None:
    """Rewriting existing record refreshes index ttl."""
    store = _Store()
    backend = StateStoreDLQBackend(store, ttl=10)
    await backend.add("id", {"value": 1})
    store.now = 9
    await backend.add("id", {"value": 2})
    store.now = 11
    assert await backend.get("id") == {"value": 2}
    assert await backend.list_all() == [{"value": 2}]
    store.now = 20
    assert await backend.get("id") is None
    assert await backend.list_all() == []


@pytest.mark.parametrize("write_no", [1, 2])
async def test_malformed_state_store_write_fails_closed(write_no: int) -> None:
    """Malformed state store write fails closed."""
    store = _Store()
    store.set = AsyncMock(side_effect=[None, False] if write_no == 2 else [False])
    backend = StateStoreDLQBackend(store)
    with pytest.raises(RuntimeError, match="write acknowledgement"):
        await backend.add("id", {"value": 1})


async def test_malformed_backend_add_cannot_acknowledge_persistent_dlq() -> None:
    """Malformed backend add cannot acknowledge persistent dlq."""
    backend = InMemoryDLQBackend()
    backend.add = AsyncMock(return_value=False)
    dlq = PersistentDeadLetterQueue(backend=backend)
    with pytest.raises(RuntimeError, match="backend acknowledgement"):
        await dlq.add(JobProtocol(id="id", name="work"), "error")
    assert dlq.get_stats()["total_added"] == 0


@pytest.mark.parametrize("persistent", [False, True])
async def test_zero_hours_purge_override(
    persistent: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero hours purge override."""
    now = time.time()
    dlq: Any = PersistentDeadLetterQueue() if persistent else DeadLetterQueue()
    added = dlq.add(JobProtocol(id="id", name="work"), "error")
    if persistent:
        await added
    monkeypatch.setattr("quadkit.tasks.dlq.core.time.time", lambda: now + 1)
    purged = dlq.purge(older_than_hours=0)
    assert (await purged if persistent else purged) == 1


async def test_retry_rejects_record_with_mismatched_id_without_removal() -> None:
    """A corrupt record cannot cause a different job to be returned."""
    backend = InMemoryDLQBackend()
    source = PersistentDeadLetterQueue(backend=backend)
    await source.add(JobProtocol(id="other", name="work"), "error")
    data = await backend.get("other")
    assert data is not None
    await backend.add("id", data)
    with pytest.raises(ValueError, match="record ID mismatch"):
        await source.retry("id")
    assert await backend.get("id") is not None


@pytest.mark.parametrize("size", [0, -1, True, 1.5])
def test_sync_dlq_rejects_invalid_capacity(size: Any) -> None:
    """Invalid capacity fails at configuration rather than during failure handling."""
    with pytest.raises(ValueError, match="positive integer"):
        DeadLetterQueue(max_size=size)


def test_sync_dlq_replacement_does_not_evict_unrelated_record() -> None:
    """Replacing a record at capacity keeps both and makes the replacement newest."""
    dlq = DeadLetterQueue(max_size=2)
    dlq.add(JobProtocol(id="a", name="work"), "error")
    dlq.add(JobProtocol(id="b", name="work"), "error")
    dlq.add(JobProtocol(id="b", name="work"), "error")
    assert dlq.get("a") is not None
    assert dlq.get("b") is not None
    dlq.add(JobProtocol(id="a", name="work"), "error")
    dlq.add(JobProtocol(id="c", name="work"), "error")
    assert dlq.get("b") is None
    assert dlq.get("a") is not None
    assert dlq.get("c") is not None


async def test_worker_requeues_when_dlq_backend_rejects_write() -> None:
    """A malformed nested backend acknowledgment cannot settle the original job."""
    from quadkit.contracts.infra.tasks import TaskQueueError
    from quadkit.tasks.backends.memory import MemoryTaskQueue
    from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices

    backend = InMemoryDLQBackend()
    backend.add = AsyncMock(return_value=False)
    dlq = PersistentDeadLetterQueue(backend=backend)
    queue = MemoryTaskQueue()

    async def fail() -> None:
        raise ValueError("failure")

    worker = TaskWorker(
        "w", queue, {"work": fail}, services=TaskWorkerServices(dead_letter_queue=dlq)
    )
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    job = await queue.dequeue()
    assert job is not None
    with pytest.raises(TaskQueueError, match="Dead-letter storage outcome is unknown"):
        await worker._process_delivery(job)
    assert await queue.get_task_count() == 1
    retried = await queue.dequeue()
    assert retried is not None
    assert retried.id == "id"
