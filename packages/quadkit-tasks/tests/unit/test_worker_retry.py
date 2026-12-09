"""Tests for T-08: TaskWorker delegates retries to injected RetryPolicyProtocol."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import JobStatus
from quadkit.tasks.config import TaskWorkerConfig
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol


class _SimpleRetryPolicy:
    """Minimal retry-policy stub: retries up to ``max_attempts`` times."""

    def __init__(self, max_attempts: int = 3) -> None:
        self._max_attempts = max_attempts

    async def execute(self, func, *args, **kwargs):  # type: ignore[no-untyped-def]
        last_exc: Exception | None = None
        for _ in range(self._max_attempts):
            try:
                return await func(*args, **kwargs)
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def __aenter__(self):  # type: ignore[no-untyped-def]
        return self

    async def __aexit__(self, *_):  # type: ignore[no-untyped-def]
        pass


@pytest.mark.asyncio
async def test_handle_job_failure_sends_to_dlq_not_queue():
    """T-08: _handle_job_failure routes failed jobs to DLQ, no re-enqueue."""
    queue = AsyncMock()
    queue.enqueue = AsyncMock()

    # DLQ.add() is synchronous — use MagicMock
    dlq = MagicMock()
    dlq.add.return_value = None

    worker = TaskWorker(
        "worker-1",
        queue,
        handler_registry={},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    worker.logger = MagicMock()

    job = JobProtocol(id="job-1", name="test", max_retries=3)
    start_time = time.time()

    await worker._handle_job_failure(
        job,
        "sensitive error detail",
        start_time,
        error_type="ValueError",
    )

    worker.logger.error.assert_called_once_with(
        "worker_job_failed_permanently",
        retry_count=0,
        error_type="ValueError",
    )
    assert "worker-1" not in str(worker.logger.error.call_args)
    assert "job-1" not in str(worker.logger.error.call_args)
    assert "sensitive error detail" not in str(worker.logger.error.call_args)

    # JobProtocol and the DLQ receive a type-only failure detail.
    assert job.status == JobStatus.FAILED
    assert job.last_error == "Task failed (ValueError)"

    # DLQ.add() should have been called (DLQ is sync)
    dlq.add.assert_called_once()
    assert dlq.add.call_args.kwargs["error"] == "Task failed (ValueError)"

    # Queue should NOT have been asked to enqueue (T-08: no re-enqueue path)
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_job_retries_in_process():
    """T-08: with an injected retry_policy, the worker delegates retries to it."""
    queue = AsyncMock()
    queue.enqueue = AsyncMock()

    call_count = 0

    async def flaky_handler() -> str:
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise ValueError(f"transient error attempt {call_count}")
        return "success"

    worker = TaskWorker(
        "worker-1",
        queue,
        handler_registry={"flaky": flaky_handler},
        services=TaskWorkerServices(retry_policy=_SimpleRetryPolicy(max_attempts=3)),
    )

    job = JobProtocol(id="job-1", name="flaky", max_retries=3)
    await worker._execute_job(job)

    # Handler should have been called 3 times: 2 failures + 1 success
    assert call_count == 3

    # JobProtocol should be marked as completed (not failed)
    assert job.status == JobStatus.COMPLETED

    # Queue should NOT have been enqueued (T-08: retries are in-process)
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_job_exhausted_retries_sends_to_dlq():
    """T-08: when all retries exhausted by policy, job ends up in DLQ."""
    queue = AsyncMock()
    queue.enqueue = AsyncMock()

    dlq = MagicMock()  # DLQ.add() is synchronous
    dlq.add.return_value = None

    private_error = "private /srv/app/users/user-42 traceback=secret"

    async def always_fails() -> None:
        raise ValueError(private_error)

    worker = TaskWorker(
        "worker-1",
        queue,
        handler_registry={"bad": always_fails},
        services=TaskWorkerServices(
            dead_letter_queue=dlq,
            retry_policy=_SimpleRetryPolicy(max_attempts=2),
        ),
    )

    job = JobProtocol(id="job-2", name="bad", max_retries=2)
    await worker._execute_job(job)

    # JobProtocol should be permanently failed without exposing raw exception text.
    assert job.status == JobStatus.FAILED
    # The handler raised ValueError. This used to read "TaskExecutionError" —
    # the worker's own wrapper — which told an operator nothing; the DLQ and
    # dashboard now report the type that actually failed.
    assert job.last_error == "Task failed (ValueError)"
    assert private_error not in str(job.last_error)
    assert "/srv/app" not in str(job.last_error)
    assert "user-42" not in str(job.last_error)

    # DLQ should have received the job once all retries exhausted
    dlq.add.assert_called_once()
    assert dlq.add.call_args.kwargs["error"] == "Task failed (ValueError)"

    # Queue should NOT have been asked to enqueue
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_job_no_retry_policy_single_attempt():
    """Without a retry_policy, the worker executes exactly once (fail-open)."""
    queue = AsyncMock()
    dlq = MagicMock()
    dlq.add.return_value = None

    call_count = 0

    async def flaky_handler() -> None:
        nonlocal call_count
        call_count += 1
        raise ValueError("transient")

    worker = TaskWorker(
        "worker-1",
        queue,
        handler_registry={"flaky": flaky_handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )

    job = JobProtocol(id="job-3", name="flaky", max_retries=5)
    await worker._execute_job(job)

    # Only called once — no retries without a policy
    assert call_count == 1
    assert job.status == JobStatus.FAILED
    dlq.add.assert_called_once()


@pytest.mark.asyncio
async def test_the_dead_letter_queue_names_the_handler_exception() -> None:
    """A handler failure must be reported as its own type, not the wrapper.

    The worker wraps a failed handler in ``TaskExecutionError``. Deriving the
    reported type from that wrapper made every handler failure read
    "Task failed (TaskExecutionError)", so the DLQ and the dashboard — the two
    places an operator looks — never named the cause. The middleware chain
    already knows the real type; the wrapper now carries it through.
    """

    async def handler() -> str:
        raise ValueError("boom")

    worker = TaskWorker(
        "worker-1",
        queue=AsyncMock(),
        handler_registry={"send_email": handler},
        services=TaskWorkerServices(),
    )
    job = JobProtocol(id="job-1", name="send_email", max_retries=0)

    assert (await worker._execute_job(job)).is_err()

    assert job.last_error == "Task failed (ValueError)"


@pytest.mark.asyncio
async def test_a_timeout_is_still_reported_as_a_timeout() -> None:
    """The carried label must not displace a typed timeout.

    ``TaskTimeoutError`` is raised by the worker itself, not by a handler, so
    it has no carried label and must keep its own name.
    """

    async def handler() -> str:
        await asyncio.sleep(5)
        return "done"

    worker = TaskWorker(
        "worker-1",
        queue=AsyncMock(),
        handler_registry={"slow": handler},
        services=TaskWorkerServices(),
        config=TaskWorkerConfig(max_timeout=0.01),
    )
    job = JobProtocol(id="job-2", name="slow", max_retries=0)

    assert (await worker._execute_job(job)).is_err()

    assert "Timeout" in (job.last_error or "")
