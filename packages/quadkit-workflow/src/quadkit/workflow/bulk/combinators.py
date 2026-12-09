"""Convenience bulk combinators built on :class:`BulkOperation`."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from typing import TYPE_CHECKING

from quadkit.workflow.bulk.models import BulkOperationError, R, T
from quadkit.workflow.bulk.operation import BulkOperation

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable

    from quadkit.workflow.bulk.models import BulkBatchResult
    from quadkit.workflow.config import BulkOperationConfig

__all__ = [
    "bulk_filter",
    "bulk_map",
    "bulk_reduce",
]


async def bulk_map(
    func: Callable[[T], R],
    items: list[T] | AsyncIterable[T],
    config: BulkOperationConfig | None = None,
) -> list[R]:
    """Apply a function to each item; raise rather than return partial results."""

    async def processor(batch: list[T]) -> list[R]:
        return [func(item) for item in batch]

    operation = BulkOperation(config, processor)
    results = []
    async with aclosing(operation.execute(items)) as batches:
        async for batch_result in batches:
            if batch_result.errors:
                raise BulkOperationError("Bulk map batch failed") from None
            results.extend(batch_result.results)
    return results


async def bulk_filter(
    items: list[T] | AsyncIterable[T],
    predicate: Callable[[T], Awaitable[bool]],
    config: BulkOperationConfig | None = None,
) -> AsyncIterator[BulkBatchResult[T, T]]:
    """Filter items using a predicate function in batches."""

    async def processor(batch: list[T]) -> list[T]:
        async def evaluate(item: T) -> bool:
            keep = await predicate(item)
            if type(keep) is not bool:
                raise TypeError("Bulk filter predicate must return a boolean")
            return keep

        # TaskGroup cancels and joins siblings on failure before a retry begins.
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(evaluate(item)) for item in batch]
        return [item for item, task in zip(batch, tasks, strict=True) if task.result()]

    operation = BulkOperation(config, processor)
    operation._allow_variable_results = True
    async with aclosing(operation.execute(items)) as batches:
        async for result in batches:
            yield result


async def bulk_reduce(
    items: list[T] | AsyncIterable[T],
    reducer: Callable[[R, T], Awaitable[R]],
    initial: R,
    config: BulkOperationConfig | None = None,
) -> R:
    """Reduce items using a reducer function sequentially."""
    result = initial
    if hasattr(items, "__aiter__"):
        async for item in items:
            result = await reducer(result, item)
    else:
        for item in items:
            result = await reducer(result, item)
    return result
