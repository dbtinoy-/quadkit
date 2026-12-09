"""Bulk resume identity, input snapshot, and migration boundaries."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit import serialization as json
from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.workflow.bulk.models import BulkOperationError, BulkOperationState
from quadkit.workflow.bulk.operation import BulkOperation
from quadkit.workflow.config import BulkOperationConfig


async def collect(iterator):
    return [item async for item in iterator]


def operation(store, processor, batch_size=1):
    return BulkOperation(
        config=BulkOperationConfig(batch_size=batch_size),
        processor=processor,
        checkpoint_store=store,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content", "order", "batch", "version", "length"])
async def test_changed_input_layout_or_version_fails_without_processing(change):
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    first = operation(store, processor)
    await collect(first.execute([1, 2], operation_id="op", checkpoint_version="v1"))
    processor.reset_mock()
    items = {"content": [1, 3], "order": [2, 1], "length": [1, 2, 3]}.get(
        change, [1, 2]
    )
    second = operation(store, processor, batch_size=2 if change == "batch" else 1)
    with pytest.raises(BulkOperationError, match="checkpoint load failed"):
        await collect(
            second.execute(
                items,
                operation_id="op",
                checkpoint_version="v2" if change == "version" else "v1",
            )
        )
    processor.assert_not_awaited()
    assert second.state is BulkOperationState.FAILED


@pytest.mark.asyncio
async def test_reordered_object_keys_resume_as_same_json_value():
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    await collect(
        operation(store, processor).execute(
            [{"a": 1, "b": 2}], operation_id="op", checkpoint_version="v1"
        )
    )
    processor.reset_mock()
    result = await collect(
        operation(store, processor).execute(
            [{"b": 2, "a": 1}], operation_id="op", checkpoint_version="v1"
        )
    )
    assert result == []
    processor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [(1,), {"x": {1, 2}}, {1: "a"}, float("nan"), object()])
async def test_unsupported_input_fails_before_cache_or_processor(bad):
    store = MemoryCacheBackend()
    store.get = AsyncMock(wraps=store.get)
    processor = AsyncMock(side_effect=lambda batch: batch)
    with pytest.raises(BulkOperationError, match="Invalid bulk checkpoint input"):
        await collect(
            operation(store, processor).execute(
                [bad], operation_id="op", checkpoint_version="v1"
            )
        )
    store.get.assert_not_awaited()
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_input_and_processor_snapshots_before_waiting_on_cache():
    entered, release = asyncio.Event(), asyncio.Event()
    store = MemoryCacheBackend()
    real_get = store.get

    async def get(key):
        entered.set()
        await release.wait()
        return await real_get(key)

    store.get = get
    first = AsyncMock(side_effect=lambda batch: batch)
    other = AsyncMock(side_effect=lambda batch: batch)
    original = [{"nested": [1]}]
    op = operation(store, first)
    task = asyncio.create_task(
        collect(op.execute(original, operation_id="op", checkpoint_version="v1"))
    )
    await entered.wait()
    original[0]["nested"].append(2)
    op.processor = other
    release.set()
    await task
    first.assert_awaited_once_with([{"nested": [1]}])
    other.assert_not_awaited()
    restored = operation(store, first)
    first.reset_mock()
    assert (
        await collect(
            restored.execute(
                [{"nested": [1]}], operation_id="op", checkpoint_version="v1"
            )
        )
        == []
    )
    first.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [None, "", 1, "\ud800", "x" * 513])
async def test_checkpoint_identity_arguments_required_and_validated(identity):
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    op = operation(store, processor)
    with pytest.raises(BulkOperationError, match="checkpoint_version"):
        await collect(op.execute([1], operation_id="op", checkpoint_version=identity))
    assert op.state is BulkOperationState.PENDING
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_checkpoint_rejected_instead_of_silent_replay():
    store = MemoryCacheBackend()
    await store.set("quadkit:workflow:bulk:checkpoint:op", "[0]")
    processor = AsyncMock(side_effect=lambda batch: batch)
    with pytest.raises(BulkOperationError, match="checkpoint load failed"):
        await collect(
            operation(store, processor).execute(
                [1], operation_id="op", checkpoint_version="v1"
            )
        )
    processor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [[True], [-1], [2], [0, 0], "not-a-list"])
async def test_v2_rejects_corrupt_completed_ids(value):
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    await collect(
        operation(store, processor).execute(
            [1, 2], operation_id="op", checkpoint_version="v1"
        )
    )
    key = "quadkit:workflow:bulk:checkpoint:op"
    envelope = json.loads((await store.get(key)).unwrap())
    envelope["completed"] = value
    await store.set(key, json.dumps_str(envelope))
    processor.reset_mock()
    with pytest.raises(BulkOperationError, match="checkpoint load failed"):
        await collect(
            operation(store, processor).execute(
                [1, 2], operation_id="op", checkpoint_version="v1"
            )
        )
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_requires_store_and_rejects_version_without_operation_id():
    processor = AsyncMock(side_effect=lambda batch: batch)
    op = BulkOperation(processor=processor)
    with pytest.raises(BulkOperationError, match="checkpoint store"):
        await collect(op.execute([1], operation_id="op", checkpoint_version="v1"))
    with pytest.raises(BulkOperationError, match="requires operation_id"):
        await collect(op.execute([1], checkpoint_version="v1"))
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpointed_retries_and_batches_get_independent_snapshots():
    store = MemoryCacheBackend()
    original = []
    seen = []
    attempts = 0

    async def processor(batch):
        nonlocal attempts
        attempts += 1
        seen.append(list(batch[0]["nested"]))
        batch[0]["nested"].append("mutation")
        if attempts == 1:
            raise RuntimeError("retry")
        return batch

    config = BulkOperationConfig(
        batch_size=1, max_concurrency=1, retry_attempts=1, retry_delay=0
    )
    op = BulkOperation(config=config, processor=processor, checkpoint_store=store)
    result = await collect(
        op.execute(
            [{"nested": original}, {"nested": original}],
            operation_id="op",
            checkpoint_version="v1",
        )
    )
    assert len(result) == 2
    assert seen == [[], [], []]
    assert original == []


@pytest.mark.asyncio
async def test_checkpoint_returned_for_different_operation_is_rejected():
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    await collect(
        operation(store, processor).execute(
            [1], operation_id="first", checkpoint_version="v1"
        )
    )
    first_key = "quadkit:workflow:bulk:checkpoint:first"
    copied = (await store.get(first_key)).unwrap()
    await store.set("quadkit:workflow:bulk:checkpoint:second", copied)
    processor.reset_mock()
    with pytest.raises(BulkOperationError, match="checkpoint load failed"):
        await collect(
            operation(store, processor).execute(
                [1], operation_id="second", checkpoint_version="v1"
            )
        )
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_cyclic_checkpoint_input_rejected():
    value = []
    value.append(value)
    processor = AsyncMock(side_effect=lambda batch: batch)
    with pytest.raises(BulkOperationError, match="Invalid bulk checkpoint input"):
        await collect(
            operation(MemoryCacheBackend(), processor).execute(
                [value], operation_id="op", checkpoint_version="v1"
            )
        )
    processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_resumed_metrics_exclude_skipped_batches():
    store = MemoryCacheBackend()
    processor = AsyncMock(side_effect=lambda batch: batch)
    await collect(
        operation(store, processor).execute(
            [1, 2], operation_id="op", checkpoint_version="v1"
        )
    )
    resumed = operation(store, processor)
    assert (
        await collect(
            resumed.execute([1, 2], operation_id="op", checkpoint_version="v1")
        )
        == []
    )
    assert resumed.metrics.total_items == 2
    assert resumed.metrics.processed_items == 0
    assert resumed.metrics.successful_items == 0
    assert resumed.metrics.success_rate == 0
