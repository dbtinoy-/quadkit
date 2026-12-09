"""Tests for dead-letter storage acknowledgement and redaction."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Err, Ok
from quadkit.tasks.dlq.core import DeadLetterQueue
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.execution._failure_handling import send_to_dlq
from quadkit.tasks.models.job import JobProtocol


def _job() -> JobProtocol:
    return JobProtocol(id="private-job", name="private-task", retry_count=2)


@pytest.mark.parametrize("persistent", [False, True])
async def test_real_sync_and_async_dlq_store_before_logging(persistent: bool) -> None:
    """Both DLQ implementations record the safe failure before success is logged."""
    dlq: Any = PersistentDeadLetterQueue() if persistent else DeadLetterQueue()
    logger = MagicMock()
    await send_to_dlq(dlq, _job(), "Task failed (ValueError)", logger_instance=logger)
    record = await dlq.get("private-job") if persistent else dlq.get("private-job")
    assert record is not None
    assert record.error == "Task failed (ValueError)"
    logger.info.assert_called_once_with("worker_job_added_to_dlq")
    assert "private-job" not in repr(logger.mock_calls)


@pytest.mark.parametrize("error", ["", "arbitrary private message"])
async def test_arbitrary_failure_details_are_redacted(error: str) -> None:
    dlq, logger, job = MagicMock(), MagicMock(), _job()
    dlq.add.return_value = None
    job.last_error = "sensitive stored error"
    await send_to_dlq(dlq, job, error, logger_instance=logger)
    dlq.add.assert_called_once_with(job=job, error="Task failed", attempt_count=2)


@pytest.mark.parametrize(
    "result", [False, True, Err(ValueError("PRIVATE_DLQ_SENTINEL")), Ok(None)]
)
async def test_unexpected_storage_result_is_not_success(result: object) -> None:
    """Non-None results fail closed instead of falsely logging a stored failure."""
    dlq, logger = MagicMock(), MagicMock()
    dlq.add.return_value = result
    with pytest.raises(TaskQueueError, match="outcome is unknown") as caught:
        await send_to_dlq(dlq, _job(), "private failure", logger_instance=logger)
    assert "PRIVATE_DLQ_SENTINEL" not in "".join(
        traceback.format_exception(caught.value)
    )
    logger.info.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_storage_exception_reports_unknown_without_raw_detail(
    asynchronous: bool,
) -> None:
    """A backend exception can occur after a write, so it is not a rejection."""
    dlq, logger = MagicMock(), MagicMock()
    dlq.add = (
        AsyncMock(side_effect=RuntimeError("private-store"))
        if asynchronous
        else MagicMock(side_effect=RuntimeError("private-store"))
    )
    with pytest.raises(TaskQueueError, match="outcome is unknown") as caught:
        await send_to_dlq(dlq, _job(), "private failure", logger_instance=logger)
    assert "private-store" not in "".join(traceback.format_exception(caught.value))
    logger.info.assert_not_called()


async def test_async_storage_is_awaited_and_cancellation_propagates() -> None:
    """Cancellation cannot be converted into a successful storage receipt."""
    entered = asyncio.Event()
    dlq, logger = MagicMock(), MagicMock()

    async def add(**_kwargs: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    dlq.add = AsyncMock(side_effect=add)
    pending = asyncio.create_task(
        send_to_dlq(dlq, _job(), "error", logger_instance=logger)
    )
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    logger.info.assert_not_called()
