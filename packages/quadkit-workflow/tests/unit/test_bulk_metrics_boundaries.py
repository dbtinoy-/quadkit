"""Bulk metrics count batch input outcomes rather than output/error records."""

import pytest

from quadkit.workflow.bulk.models import (
    BulkBatchResult,
    BulkItemError,
    BulkOperationMetrics,
)
from quadkit.workflow.bulk.operation import BulkOperation
from quadkit.workflow.config import BulkOperationConfig


@pytest.mark.asyncio
async def test_variable_output_counts_inputs_not_outputs():
    async def processor(batch):
        return batch[:1]

    op = BulkOperation(BulkOperationConfig(batch_size=3), processor)
    op._allow_variable_results = True
    results = [result async for result in op.execute([1, 2, 3])]
    assert results[0].success_count == 3
    assert op.metrics.successful_items == op.metrics.processed_items == 3
    assert op.metrics.failed_items == 0
    assert op.metrics.success_rate == 100


@pytest.mark.asyncio
async def test_failed_batch_counts_all_inputs_even_if_processor_mutates_list():
    async def processor(batch):
        batch.clear()
        raise RuntimeError("private")

    op = BulkOperation(BulkOperationConfig(batch_size=3, retry_attempts=0), processor)
    results = [result async for result in op.execute([1, 2, 3])]
    assert results[0].items == [1, 2, 3]
    assert results[0].error_count == 3
    assert len(results[0].errors) == 1
    assert op.metrics.failed_items == op.metrics.processed_items == 3
    assert op.metrics.failed_batches == 1


@pytest.mark.asyncio
async def test_processor_cannot_evade_count_validation_by_mutating_batch():
    async def processor(batch):
        batch.pop()
        return batch

    op = BulkOperation(BulkOperationConfig(batch_size=3, retry_attempts=0), processor)
    results = [result async for result in op.execute([1, 2, 3])]
    assert results[0].error_count == 3
    assert results[0].items == [1, 2, 3]


def test_operation_level_error_does_not_invent_failed_batch():
    metrics = BulkOperationMetrics()
    metrics.record_error(RuntimeError("private"))
    assert metrics.failed_batches == 0
    assert len(metrics.errors) == 1
    assert "private" not in metrics.errors[0].error


def test_partial_or_multiple_error_records_classify_whole_batch():
    error = BulkItemError(0, "failure", "Error", 0, 0.0)
    result = BulkBatchResult(0, [1, 2], [1], [error, error], 0.0, 1.0)
    assert result.success_count == 0
    assert result.error_count == 2
    metrics = BulkOperationMetrics()
    metrics.record_batch_result(result)
    assert (metrics.successful_items, metrics.failed_items) == (0, 2)


@pytest.mark.asyncio
async def test_retry_uses_original_list_membership():
    attempts = []

    async def processor(batch):
        attempts.append(list(batch))
        if len(attempts) == 1:
            batch.clear()
            raise RuntimeError("retry")
        return batch

    op = BulkOperation(
        BulkOperationConfig(batch_size=2, retry_attempts=1, retry_delay=0), processor
    )
    results = [result async for result in op.execute([1, 2])]
    assert attempts == [[1, 2], [1, 2]]
    assert results[0].success_count == 2
    assert op.metrics.total_retries == 1


@pytest.mark.asyncio
async def test_variable_output_cannot_inflate_input_success_rate():
    async def processor(batch):
        return batch * 4

    op = BulkOperation(BulkOperationConfig(batch_size=2), processor)
    op._allow_variable_results = True
    results = [result async for result in op.execute([1, 2])]
    assert len(results[0].results) == 8
    assert results[0].success_count == 2
    assert op.metrics.success_rate == 100
