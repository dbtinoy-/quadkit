"""Single-use bulk admission and cooperative cancellation boundaries."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.core.result import Ok
from quadkit.workflow.bulk.models import (
    BulkOperationCancelledError,
    BulkOperationError,
    BulkOperationState,
)
from quadkit.workflow.bulk.operation import BulkOperation
from quadkit.workflow.config import BulkOperationConfig


async def identity(batch):
    return batch


async def collect(iterator):
    return [item async for item in iterator]


@pytest.mark.asyncio
async def test_admission_reserved_before_async_input_collection():
    entered, release = asyncio.Event(), asyncio.Event()

    async def source():
        entered.set()
        await release.wait()
        yield 1

    operation = BulkOperation(processor=identity)
    task = asyncio.create_task(collect(operation.execute(source())))
    await entered.wait()
    assert operation.state == BulkOperationState.RUNNING
    with pytest.raises(BulkOperationError, match="current state"):
        await collect(operation.execute([2]))
    release.set()
    assert len(await task) == 1
    assert operation.state == BulkOperationState.COMPLETED


@pytest.mark.asyncio
async def test_cancel_during_active_batch_does_not_report_completion():
    entered, release = asyncio.Event(), asyncio.Event()
    complete = AsyncMock()

    async def processor(batch):
        entered.set()
        await release.wait()
        return batch

    operation = BulkOperation(processor=processor, on_complete=complete)
    task = asyncio.create_task(collect(operation.execute([1])))
    await entered.wait()
    await operation.cancel()
    assert not task.done()  # cooperative, the active processor is not interrupted
    release.set()
    with pytest.raises(BulkOperationCancelledError):
        await task
    assert operation.state == BulkOperationState.CANCELLED
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_input_stops_before_processing():
    entered, release = asyncio.Event(), asyncio.Event()
    processor = AsyncMock(side_effect=identity)

    async def source():
        entered.set()
        await release.wait()
        yield 1

    operation = BulkOperation(processor=processor)
    task = asyncio.create_task(collect(operation.execute(source())))
    await entered.wait()
    await operation.shutdown()
    release.set()
    with pytest.raises(BulkOperationCancelledError):
        await task
    assert operation.state == BulkOperationState.CANCELLED
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_exception_and_input_failure_do_not_report_success():
    store = MagicMock()
    store.get = AsyncMock(return_value=Ok(None))
    store.set = AsyncMock(side_effect=OSError("private database detail"))
    complete = AsyncMock()
    operation = BulkOperation(
        processor=identity, checkpoint_store=store, on_complete=complete
    )
    with pytest.raises(BulkOperationError, match="batch execution failed") as exc:
        await collect(
            operation.execute([1], operation_id="op", checkpoint_version="v1")
        )
    assert "private" not in str(exc.value)
    assert operation.state == BulkOperationState.FAILED
    complete.assert_not_awaited()

    async def bad_source():
        raise OSError("input unavailable")
        yield 1

    operation = BulkOperation(processor=identity)
    with pytest.raises(OSError, match="input unavailable"):
        await collect(operation.execute(bad_source()))
    assert operation.state == BulkOperationState.FAILED
    assert operation.metrics.end_time is not None


@pytest.mark.asyncio
async def test_cancel_does_not_overwrite_completed_state():
    operation = BulkOperation(
        config=BulkOperationConfig(batch_size=1), processor=identity
    )
    await collect(operation.execute([1]))
    await operation.cancel()
    assert operation.state == BulkOperationState.COMPLETED


@pytest.mark.asyncio
async def test_cancellation_between_yields_prevents_remaining_results_and_completion():
    complete = AsyncMock()
    operation = BulkOperation(
        config=BulkOperationConfig(batch_size=1),
        processor=identity,
        on_complete=complete,
    )
    iterator = operation.execute([1, 2])
    await anext(iterator)
    await operation.cancel()
    with pytest.raises(BulkOperationCancelledError):
        await anext(iterator)
    assert operation.state == BulkOperationState.CANCELLED
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_caller_cancellation_marks_failure_and_cancels_processor():
    entered, finished = asyncio.Event(), asyncio.Event()

    async def processor(batch):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
        return batch

    operation = BulkOperation(processor=processor)
    task = asyncio.create_task(collect(operation.execute([1])))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    assert operation.state == BulkOperationState.FAILED


@pytest.mark.asyncio
async def test_close_after_cooperative_cancel_preserves_cancelled_state():
    operation = BulkOperation(
        config=BulkOperationConfig(batch_size=1), processor=identity
    )
    iterator = operation.execute([1, 2])
    await anext(iterator)
    await operation.cancel()
    await iterator.aclose()
    assert operation.state == BulkOperationState.CANCELLED
