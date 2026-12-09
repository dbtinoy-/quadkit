"""Dead-letter durability across a worker restart.

The settlement policy this branch settled on is ``ack`` *after* a confirmed
dead-letter write. That is only safe if the write outlives the process: with
``ack`` the queue holds no copy of the job, so the DLQ is the sole record of
the failure.

Two defaults in this package are in-memory and silently give no durability at
all:

* ``DeadLetterQueue()`` — the fallback at ``execution/worker.py`` and
  ``execution/pool.py``, a per-process ``OrderedDict``.
* ``PersistentDeadLetterQueue()`` — despite the name and the module docstring
  about surviving restarts, ``persistent.py`` defaults to
  ``InMemoryDLQBackend()``.

These tests pin the difference: a worker that settles a failed job into a
backend-backed DLQ leaves a record that a *fresh* queue and DLQ can still read,
and the in-memory defaults do not.

What "restart" means here, precisely: every in-process object is discarded and
rebuilt over storage the tests own. That proves the record is written *through*
the backend rather than parked in the queue object, and nothing more. It is not
a process kill, not a new interpreter, and not a failure between the DLQ write
and the acknowledgement — the worker in these tests runs to completion, so the
window the settlement policy actually depends on is never exercised. It also
says nothing about concurrent writers, retention purging, or a lost
acknowledgement reply. Treat this as evidence that the default backends differ,
not as a durability guarantee.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.dlq.backend import InMemoryDLQBackend, StateStoreDLQBackend
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol

__all__: list[str] = []


class DictStateStore:
    """Minimal ``StateStoreProtocol`` double with no process affinity.

    Standing in for Redis or SQL: what makes the record survive a restart is
    that the storage lives outside the object being recreated, so the double
    deliberately keeps its data in a dict owned by the *test*, not by the DLQ.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.set_calls: list[tuple[str, Any, int | None]] = []

    async def get(self, key: str) -> Any | None:
        return self._data.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.set_calls.append((key, value, ttl))
        self._data[key] = value

    async def delete(self, key: str) -> bool:
        return self._data.pop(key, None) is not None

    async def exists(self, key: str) -> bool:
        return key in self._data


def _failed_job() -> JobProtocol:
    return JobProtocol(
        id="job-durability",
        name="work",
        correlation_id="corr",
        causation_id="cause",
    )


async def _run_failing_worker(dlq: Any) -> None:
    """Drive one terminal failure through a fresh worker and queue."""

    async def handler() -> None:
        raise ValueError("private failure")

    queue = MemoryTaskQueue()
    worker = TaskWorker(
        "worker",
        queue,
        {"work": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    job = _failed_job()
    assert (await queue.enqueue(job)).is_ok()
    delivered = await queue.dequeue()
    assert delivered is not None
    # ``_process_delivery`` settles the delivery itself and returns True when a
    # task was handled. The failure outcome is reported through the DLQ and the
    # result store; the boolean says a delivery was processed, not that the job
    # succeeded.
    assert await worker._process_delivery(delivered) is True
    assert await queue.get_task_count() == 0


@pytest.mark.asyncio
async def test_state_store_backed_dlq_survives_worker_restart() -> None:
    """A record written through a state-store backend outlives its DLQ object."""
    store_data: dict[str, Any] = {}
    await _run_failing_worker(
        PersistentDeadLetterQueue(
            backend=StateStoreDLQBackend(DictStateStore(store_data))
        )
    )

    # Simulate a restart only in the narrow sense the docstring admits: every
    # in-process object is discarded and a new DLQ is constructed over the same
    # external storage. No process is killed and no interpreter is started.
    assert store_data, "the failed job was never written to external storage"
    restarted = PersistentDeadLetterQueue(
        backend=StateStoreDLQBackend(DictStateStore(store_data))
    )
    record = await restarted.get("job-durability")
    assert record is not None, "the failure record did not survive the restart"
    assert record.error == "Task failed (ValueError)"
    # The correlation/causation pair proves the record is the same job, not a
    # second copy reconstructed from the index.
    assert (record.job.correlation_id, record.job.causation_id) == ("corr", "cause")
    # ``list_failed`` is documented to return serialised dicts, unlike ``get``
    # which rebuilds a FailureRecord — hence the flat ``job_*`` keys here.
    listed = await restarted.list_failed(limit=10)
    assert [item["job_id"] for item in listed] == ["job-durability"]
    assert listed[0]["job_correlation_id"] == "corr"


@pytest.mark.asyncio
async def test_persistent_dlq_default_backend_is_not_durable() -> None:
    """``PersistentDeadLetterQueue()`` alone keeps nothing outside the process.

    This is the trap the name sets: the default backend is in-memory, so a
    restart loses the record even though the class is called persistent.
    """
    default_dlq = PersistentDeadLetterQueue()
    await _run_failing_worker(default_dlq)
    assert await default_dlq.get("job-durability") is not None

    restarted = PersistentDeadLetterQueue()
    assert await restarted.get("job-durability") is None, (
        "a no-argument PersistentDeadLetterQueue unexpectedly shared state across "
        "restarts; if this ever passes, the default backend became durable and "
        "the durability note in reviews/2026-11-26/REBASE_ANALYSIS.md is stale"
    )


@pytest.mark.asyncio
async def test_in_memory_backend_does_not_survive_restart() -> None:
    """The same expectation stated against the backend directly."""
    store = InMemoryDLQBackend()
    dlq = PersistentDeadLetterQueue(backend=store)
    await _run_failing_worker(dlq)
    assert await dlq.get("job-durability") is not None

    fresh_backend = InMemoryDLQBackend()
    assert await fresh_backend.get("job-durability") is None
