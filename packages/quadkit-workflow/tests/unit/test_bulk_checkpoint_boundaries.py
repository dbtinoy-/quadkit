"""Bulk checkpoint validation, acknowledgement, and same-run ordering."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit import serialization as json
from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.result import Err, Ok
from quadkit.workflow.bulk.models import BulkOperationError, BulkOperationState
from quadkit.workflow.bulk.operation import BulkOperation
from quadkit.workflow.config import BulkOperationConfig


async def collect(iterator):
    return [item async for item in iterator]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        Err("private"),
        None,
        Ok("not json"),
        Ok("[true]"),
        Ok("[-1]"),
        Ok("[2]"),
        Ok("[0,0]"),
        Ok('"0"'),
        Ok({}),
        Ok(b"\xff"),
    ],
)
async def test_invalid_read_never_restarts_processing(response):
    store = MagicMock()
    store.get = AsyncMock(return_value=response)
    processor = AsyncMock(side_effect=lambda batch: batch)
    operation = BulkOperation(
        config=BulkOperationConfig(batch_size=1),
        processor=processor,
        checkpoint_store=store,
    )
    with pytest.raises(BulkOperationError, match="checkpoint load failed") as error:
        await collect(
            operation.execute([0, 1], operation_id="private", checkpoint_version="v1")
        )
    assert "private" not in str(error.value)
    assert operation.state is BulkOperationState.FAILED
    processor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [Err("private"), None, Ok(True), Ok(0)])
async def test_failed_or_malformed_write_is_not_reported_complete(reply):
    store = MagicMock()
    store.get = AsyncMock(return_value=Ok(None))
    store.set = AsyncMock(return_value=reply)
    processor = AsyncMock(side_effect=lambda batch: batch)
    operation = BulkOperation(processor=processor, checkpoint_store=store)
    with pytest.raises(BulkOperationError, match="batch execution failed"):
        await collect(
            operation.execute([1], operation_id="op", checkpoint_version="v1")
        )
    processor.assert_awaited_once()
    assert operation.state is BulkOperationState.FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [Err("private"), None, Ok(None), Ok(1)])
async def test_invalid_delete_acknowledgements_fail(reply):
    store = MagicMock()
    store.delete = AsyncMock(return_value=reply)
    operation = BulkOperation(checkpoint_store=store)
    with pytest.raises(BulkOperationError, match="checkpoint delete failed") as error:
        await operation.clear_checkpoint("private")
    assert "private" not in str(error.value)


@pytest.mark.asyncio
async def test_actual_memory_backend_resume_and_clear():
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    config = BulkOperationConfig(batch_size=1, max_concurrency=3)
    first = BulkOperation(config=config, processor=processor, checkpoint_store=store)
    assert (
        len(
            await collect(
                first.execute([1, 2, 3], operation_id="op", checkpoint_version="v1")
            )
        )
        == 3
    )
    processor.reset_mock()
    second = BulkOperation(config=config, processor=processor, checkpoint_store=store)
    assert (
        await collect(
            second.execute([1, 2, 3], operation_id="op", checkpoint_version="v1")
        )
        == []
    )
    processor.assert_not_awaited()
    await second.clear_checkpoint("op")
    await second.clear_checkpoint("op")  # absent is a valid acknowledgement
    third = BulkOperation(config=config, processor=processor, checkpoint_store=store)
    assert (
        len(
            await collect(
                third.execute([1, 2, 3], operation_id="op", checkpoint_version="v1")
            )
        )
        == 3
    )


@pytest.mark.asyncio
async def test_concurrent_completions_cannot_overwrite_newer_snapshot_in_same_run():
    first_write_started, release_first, second_started = (
        asyncio.Event() for _ in range(3)
    )
    writes = []

    async def save(key, value, ttl):
        ids = json.loads(value)["completed"]
        writes.append(ids)
        if len(writes) == 1:
            first_write_started.set()
            await release_first.wait()
        return Ok(None)

    async def process(batch):
        if batch == [1]:
            await first_write_started.wait()
            second_started.set()
        return batch

    store = MagicMock()
    store.get = AsyncMock(return_value=Ok(None))
    store.set = AsyncMock(side_effect=save)
    operation = BulkOperation(
        config=BulkOperationConfig(batch_size=1, max_concurrency=2),
        processor=process,
        checkpoint_store=store,
    )
    task = asyncio.create_task(
        collect(operation.execute([0, 1], operation_id="op", checkpoint_version="v1"))
    )
    await second_started.wait()
    assert writes == [[0]]
    release_first.set()
    assert len(await task) == 2
    assert writes == [[0], [0, 1]]


@pytest.mark.asyncio
async def test_write_failure_after_commit_has_unknown_outcome():
    store = MemoryCacheBackend()
    real_set = store.set

    async def ambiguous(*args, **kwargs):
        assert (await real_set(*args, **kwargs)).is_ok()
        return Err("private")

    store.set = ambiguous
    processor = AsyncMock(side_effect=lambda batch: batch)
    operation = BulkOperation(processor=processor, checkpoint_store=store)
    with pytest.raises(BulkOperationError, match="batch execution failed"):
        await collect(
            operation.execute([1], operation_id="op", checkpoint_version="v1")
        )
    saved = (await store.get("quadkit:workflow:bulk:checkpoint:op")).unwrap()
    assert json.loads(saved)["completed"] == [0]
    assert operation.state is BulkOperationState.FAILED


@pytest.mark.asyncio
async def test_cancel_during_checkpoint_save_does_not_invent_acknowledgement():
    entered = asyncio.Event()
    store = MagicMock()
    store.get = AsyncMock(return_value=Ok(None))

    async def save(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    store.set = AsyncMock(side_effect=save)
    operation = BulkOperation(
        processor=AsyncMock(side_effect=lambda x: x), checkpoint_store=store
    )
    task = asyncio.create_task(
        collect(operation.execute([1], operation_id="op", checkpoint_version="v1"))
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert operation.state is BulkOperationState.FAILED


@pytest.mark.asyncio
async def test_raised_read_and_delete_errors_are_redacted():
    store = MagicMock()
    store.get = AsyncMock(side_effect=OSError("private path"))
    store.delete = AsyncMock(side_effect=OSError("private path"))
    processor = AsyncMock(side_effect=lambda batch: batch)
    operation = BulkOperation(processor=processor, checkpoint_store=store)
    with pytest.raises(BulkOperationError, match="checkpoint load failed") as error:
        await collect(
            operation.execute([1], operation_id="private", checkpoint_version="v1")
        )
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    processor.assert_not_awaited()
    with pytest.raises(BulkOperationError, match="checkpoint delete failed") as error:
        await operation.clear_checkpoint("private")
    assert "private" not in str(error.value)
