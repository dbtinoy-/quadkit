"""Bulk retry iteration, cancellation, and configuration stability."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.workflow.bulk.models import BulkOperationCancelledError, BulkOperationError
from quadkit.workflow.bulk.operation import BulkOperation
from quadkit.workflow.config import BulkOperationConfig


async def collect(iterator):
    return [item async for item in iterator]


@pytest.mark.asyncio
async def test_many_zero_delay_retries_do_not_overflow_stack_or_exponent(monkeypatch):
    monkeypatch.setattr("quadkit.workflow.bulk.operation.logger", MagicMock())
    count = 0

    async def processor(batch):
        nonlocal count
        count += 1
        if count <= 1200:
            raise OSError("private")
        return batch

    operation = BulkOperation(
        config=BulkOperationConfig(retry_attempts=1200, retry_delay=0, timeout=10),
        processor=processor,
    )
    result = await collect(operation.execute([1]))
    assert count == 1201
    assert result[0].retry_count == 1200
    assert result[0].results == [1]
    assert result[0].errors == []


@pytest.mark.asyncio
async def test_cooperative_cancel_prevents_retry_after_active_failure():
    entered, release = asyncio.Event(), asyncio.Event()
    count = 0

    async def processor(batch):
        nonlocal count
        count += 1
        entered.set()
        await release.wait()
        raise OSError("private")

    operation = BulkOperation(
        config=BulkOperationConfig(retry_attempts=5, retry_delay=0), processor=processor
    )
    task = asyncio.create_task(collect(operation.execute([1])))
    await entered.wait()
    await operation.cancel()
    release.set()
    with pytest.raises(BulkOperationCancelledError):
        await task
    assert count == 1


@pytest.mark.asyncio
async def test_running_batch_uses_captured_config_after_source_wait():
    entered, release = asyncio.Event(), asyncio.Event()
    config = BulkOperationConfig(
        batch_size=1, retry_attempts=1, retry_delay=0, timeout=10
    )
    attempts = []

    async def source():
        entered.set()
        await release.wait()
        yield 1
        yield 2

    async def processor(batch):
        attempts.append(list(batch))
        if attempts.count(batch) == 1:
            raise ValueError("retry")
        return batch

    operation = BulkOperation(config=config, processor=processor)
    task = asyncio.create_task(collect(operation.execute(source())))
    await entered.wait()
    config.batch_size = 2
    config.retry_attempts = 0
    config.timeout = float("nan")
    release.set()
    results = await task
    assert len(results) == 2
    assert sorted(attempts) == [[1], [1], [2], [2]]
    assert all(not result.errors for result in results)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("batch_size", True),
        ("max_concurrency", 0),
        ("max_concurrency", True),
        ("retry_attempts", -1),
        ("retry_attempts", True),
        ("retry_delay", float("nan")),
        ("retry_delay", float("inf")),
        ("retry_delay", -0.1),
        ("timeout", float("nan")),
        ("timeout", float("inf")),
        ("timeout", False),
        ("timeout", 0),
    ],
)
def test_invalid_mutated_config_rejected_at_construction(field, value):
    config = BulkOperationConfig()
    setattr(config, field, value)
    with pytest.raises(BulkOperationError, match=f"Invalid bulk {field}"):
        BulkOperation(config=config)


@pytest.mark.asyncio
async def test_invalid_config_mutation_before_start_fails_before_source_or_processor():
    config = BulkOperationConfig()
    processor = AsyncMock()
    source_entered = False

    async def source():
        nonlocal source_entered
        source_entered = True
        yield 1

    operation = BulkOperation(config=config, processor=processor)
    config.retry_delay = float("nan")
    with pytest.raises(BulkOperationError, match="Invalid bulk retry_delay"):
        await collect(operation.execute(source()))
    assert not source_entered
    processor.assert_not_awaited()
