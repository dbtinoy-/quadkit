"""Failure and task-lifetime boundaries for bulk convenience functions."""

import asyncio

import pytest

from quadkit.workflow.bulk.combinators import bulk_filter, bulk_map
from quadkit.workflow.bulk.models import BulkOperationError
from quadkit.workflow.config import BulkOperationConfig


@pytest.mark.asyncio
async def test_bulk_map_raises_instead_of_returning_partial_success():
    calls = []

    def process(value):
        calls.append(value)
        if value == 2:
            raise RuntimeError("private payload")
        return value * 2

    with pytest.raises(BulkOperationError, match="Bulk map batch failed") as error:
        await bulk_map(
            process, [1, 2, 3], BulkOperationConfig(batch_size=1, retry_attempts=0)
        )
    assert "private" not in str(error.value)
    assert calls == [1, 2, 3]  # other batches may already have run


@pytest.mark.asyncio
async def test_bulk_map_retries_can_reapply_prior_effects():
    calls = []

    def process(value):
        calls.append(value)
        if value == 2 and calls.count(2) == 1:
            raise RuntimeError("retry")
        return value

    assert await bulk_map(
        process,
        [1, 2],
        BulkOperationConfig(batch_size=2, retry_attempts=1, retry_delay=0),
    ) == [1, 2]
    assert calls == [1, 2, 1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [1, 0, None, "true", []])
async def test_filter_rejects_non_boolean_predicate(invalid):
    async def predicate(_item):
        return invalid

    results = [
        r
        async for r in bulk_filter(
            [1, 2], predicate, BulkOperationConfig(retry_attempts=0)
        )
    ]
    assert len(results) == 1
    assert results[0].results == []
    assert results[0].error_count == 2


@pytest.mark.asyncio
async def test_filter_joins_failed_attempt_siblings_before_retry():
    sibling_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def predicate(item):
        calls.append(item)
        if item == 1 and calls.count(1) == 1:
            await sibling_started.wait()
            raise RuntimeError("failure")
        if item == 2 and calls.count(2) == 1:
            sibling_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release.wait()
        return True

    async def collect():
        return [
            result
            async for result in bulk_filter(
                [1, 2],
                predicate,
                BulkOperationConfig(batch_size=2, retry_attempts=1, retry_delay=0),
            )
        ]

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(cleanup_started.wait(), 2)
        assert calls == [1, 2]
    finally:
        release.set()
    results = await asyncio.wait_for(task, 2)
    assert calls == [1, 2, 1, 2]
    assert results[0].results == [1, 2]
    assert results[0].retry_count == 1


@pytest.mark.asyncio
async def test_filter_caller_cancellation_joins_predicate_tasks():
    started, finished = asyncio.Event(), asyncio.Event()

    async def predicate(item):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async def collect():
        return [result async for result in bulk_filter([1], predicate)]

    task = asyncio.create_task(collect())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_filter_close_closes_owned_operation(monkeypatch):
    from quadkit.workflow.bulk import combinators
    from quadkit.workflow.bulk.models import BulkOperationState
    from quadkit.workflow.bulk.operation import BulkOperation

    operations = []

    class RecordingOperation(BulkOperation):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            operations.append(self)

    monkeypatch.setattr(combinators, "BulkOperation", RecordingOperation)

    async def predicate(item):
        return True

    iterator = combinators.bulk_filter(
        [1, 2], predicate, BulkOperationConfig(batch_size=1)
    )
    await anext(iterator)
    assert operations[0].state is BulkOperationState.RUNNING
    await iterator.aclose()
    assert operations[0].state is BulkOperationState.FAILED
    assert operations[0].metrics.end_time is not None
