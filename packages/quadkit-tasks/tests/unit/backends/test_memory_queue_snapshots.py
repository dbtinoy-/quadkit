"""Snapshot behavior at memory queue admission and inspection boundaries."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.exceptions import TaskValidationError
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol, JobResult
from quadkit.tasks.results.core import InMemoryResultStore


class _CopyFailure:
    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        """Simulate a sensitive failure inside application-defined copy code."""
        raise RuntimeError("PRIVATE_COPY_SENTINEL")


class _CopyOnce:
    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        """Produce a snapshot which cannot itself be copied."""
        return _CopyFailure()


class _SelfCopyJob(JobProtocol):
    def __deepcopy__(self, memo: dict[int, Any]) -> JobProtocol:
        """Return an invalid top-level snapshot."""
        return self


class _ChangedIdJob(JobProtocol):
    def __deepcopy__(self, memo: dict[int, Any]) -> JobProtocol:
        """Return a snapshot with a different identity."""
        return JobProtocol(id="other", name=self.name)


class _MutatingIdJob(JobProtocol):
    def __deepcopy__(self, memo: dict[int, Any]) -> JobProtocol:
        """Change both original and copied identities inside the copy hook."""
        self.id = "other"
        return JobProtocol(id=self.id, name=self.name)


async def test_input_and_inspection_do_not_share_nested_payload() -> None:
    """Admission and pending/in-flight inspection detach ordinary nested values."""
    queue = MemoryTaskQueue()
    source = JobProtocol(
        id="id",
        name="work",
        args=(["argument"],),
        kwargs={"payload": {"items": [1]}},
        depends_on=["first"],
        result=JobResult.ok({"value": [1]}),
    )
    assert (await queue.enqueue(source)).is_ok()
    source.args[0].append("changed")
    source.kwargs["payload"]["items"].append(2)
    source.depends_on.append("changed")
    assert source.result is not None
    source.result.data["value"].append(2)
    pending = await queue.get_job("id")
    assert pending is not None
    assert pending.args == (["argument"],)
    assert pending.kwargs == {"payload": {"items": [1]}}
    assert pending.depends_on == ["first"]
    assert pending.result is not None
    assert pending.result.data == {"value": [1]}
    pending.kwargs["payload"]["items"].append(3)
    delivery = await queue.dequeue()
    assert delivery is not None
    assert delivery.kwargs == {"payload": {"items": [1]}}
    inspection = await queue.get_job("id")
    assert inspection is not None
    inspection.args[0].append("inspection")
    inspection.kwargs["payload"]["items"].append(4)
    assert delivery.args == (["argument"],)
    assert delivery.kwargs == {"payload": {"items": [1]}}
    await queue.ack("id")


async def test_duck_typed_job_remains_supported() -> None:
    """Admission does not require a JobProtocol subclass."""

    class Job:
        id = "id"
        name = "work"
        priority = 0
        created_at = 0.0
        scheduled_at = None

        def __init__(self) -> None:
            self.kwargs = {"items": [1]}

    queue = MemoryTaskQueue()
    job = Job()
    assert (await queue.enqueue(job)).is_ok()  # type: ignore[arg-type]
    job.kwargs["items"].append(2)
    delivery = await queue.dequeue()
    assert delivery is not None
    assert delivery.kwargs == {"items": [1]}


async def test_worker_executes_accepted_snapshot() -> None:
    """Actual worker input is unaffected by producer or inspection mutations."""
    queue = MemoryTaskQueue()
    results = InMemoryResultStore()

    async def handler(payload: dict[str, list[int]]) -> dict[str, list[int]]:
        payload["items"].append(3)
        return payload

    worker = TaskWorker(
        "worker",
        queue,
        {"work": handler},
        services=TaskWorkerServices(result_store=results),
    )
    source = JobProtocol(id="id", name="work", kwargs={"payload": {"items": [1]}})
    assert (await queue.enqueue(source)).is_ok()
    source.kwargs["payload"]["items"].append(2)
    peek = await queue.get_job("id")
    assert peek is not None
    peek.kwargs["payload"]["items"].append(4)
    delivery = await queue.dequeue()
    assert delivery is not None
    await worker._process_delivery(delivery)
    stored = await results.get("id")
    assert stored is not None
    assert stored.data == {"items": [1, 3]}
    assert source.kwargs["payload"]["items"] == [1, 2]
    assert await queue.get_job("id") is None


async def test_inflight_changes_are_still_requeued() -> None:
    """Redelivery preserves existing in-flight mutation behavior."""
    queue = MemoryTaskQueue()
    assert (
        await queue.enqueue(JobProtocol(id="id", name="work", kwargs={"x": []}))
    ).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    delivery.kwargs["x"].append(1)
    delivery.id = "changed"
    await queue.nack("id")
    retry = await queue.dequeue()
    assert retry is not None
    assert retry.id == "id"
    assert retry.kwargs == {"x": [1]}


@pytest.mark.parametrize(
    "job",
    [
        JobProtocol(id="id", name="work", kwargs={"x": _CopyFailure()}),
        _SelfCopyJob(id="id", name="work"),
        _ChangedIdJob(id="id", name="work"),
        _MutatingIdJob(id="id", name="work"),
    ],
)
async def test_failed_admission_does_not_reserve_id_or_insert(job: JobProtocol) -> None:
    """Failed copies reject cleanly without changing queue state or leaking details."""
    queue = MemoryTaskQueue()
    await queue.enqueue(JobProtocol(id="existing", name="work"))
    outcome = await queue.enqueue(job)
    assert outcome.is_err()
    error = outcome.unwrap_err()
    assert isinstance(error, TaskValidationError)
    assert error.__context__ is None
    assert "PRIVATE_COPY_SENTINEL" not in "".join(traceback.format_exception(error))
    assert await queue.get_task_count() == 1
    assert await queue.get_job("id") is None
    assert (await queue.enqueue(JobProtocol(id="id", name="valid"))).is_ok()
    assert (await queue.dequeue()).id == "existing"
    assert (await queue.dequeue()).id == "id"


async def test_failed_inspection_does_not_remove_pending_or_inflight() -> None:
    """An independently failing read leaves the delivery available for processing."""
    queue = MemoryTaskQueue()
    assert (
        await queue.enqueue(
            JobProtocol(id="id", name="work", kwargs={"x": _CopyOnce()})
        )
    ).is_ok()
    for in_flight in (False, True):
        if in_flight:
            delivery = await queue.dequeue()
            assert delivery is not None
        with pytest.raises(
            TaskValidationError, match="Unable to snapshot queued task"
        ) as error:
            await queue.get_job("id")
        assert error.value.__context__ is None
    delivery.kwargs["x"] = "repaired"
    await queue.nack("id")
    assert await queue.get_task_count() == 1
    assert (await queue.dequeue()).id == "id"
    await queue.ack("id")


async def test_admission_snapshots_before_awaited_hook() -> None:
    """Producer mutations while an enqueue hook waits do not change queued data."""
    queue = MemoryTaskQueue()
    entered, resume = asyncio.Event(), asyncio.Event()

    class Hooks:
        async def call_action(self, _name: str, *, payload: object) -> None:
            entered.set()
            await resume.wait()

    queue.set_hook_registry(Hooks())
    source = JobProtocol(id="id", name="work", kwargs={"x": [1]})
    pending = asyncio.create_task(queue.enqueue(source))
    await asyncio.wait_for(entered.wait(), 2)
    source.kwargs["x"].append(2)
    resume.set()
    assert (await pending).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    assert delivery.kwargs == {"x": [1]}
