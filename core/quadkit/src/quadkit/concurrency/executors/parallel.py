"""Parallel execution utilities using asyncio task coordination."""

from __future__ import annotations

import asyncio
import inspect
from typing import TYPE_CHECKING, Any, TypeVar

from quadkit.contracts.core import ExecutionStrategy

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

T = TypeVar("T")
R = TypeVar("R")


class Parallel:
    """Structured parallel execution via asyncio.

    Provides a high-level API for running multiple async operations
    with different execution strategies.
    """

    @staticmethod
    async def map(
        items: Iterable[T],
        func: Callable[[T], Awaitable[R]],
    ) -> list[R]:
        """Apply an async function to each item in parallel.

        Args:
            items: Items to process.
            func: Async function to apply to each item.

        Returns:
            Results in the same order as items.
        """
        return list(await asyncio.gather(*[func(item) for item in items]))

    @staticmethod
    async def gather(
        *awaitables: Awaitable[T],
    ) -> list[T]:
        """Run awaitables in parallel and return all results.

        Raises on first exception.

        Args:
            awaitables: Awaitables to run concurrently.

        Returns:
            Results in the same order as awaitables.
        """
        return list(await asyncio.gather(*awaitables))

    @staticmethod
    async def all_settled(
        *awaitables: Awaitable[T],
    ) -> list[T | BaseException]:
        """Run all awaitables and return results or exceptions for each.

        Never raises — exceptions are returned as values.

        Args:
            awaitables: Awaitables to run concurrently.

        Returns:
            Results or exceptions in the same order.
        """
        return list(await asyncio.gather(*awaitables, return_exceptions=True))

    @staticmethod
    async def execute(
        *awaitables: Awaitable[T],
        strategy: ExecutionStrategy = ExecutionStrategy.GATHER,
    ) -> Any:
        """Execute multiple awaitables with a specific strategy.

        Args:
            awaitables: The awaitables to execute.
            strategy: The execution strategy to use.

        Returns:
            List of results. For ALL_SETTLED, exceptions are included as values.
            For RACE, returns the first completed result; simultaneous
            completions use input order. RACE and AS_COMPLETED cancel and join
            outstanding awaitables on completion, failure or cancellation.
            GATHER and ALL_SETTLED retain asyncio.gather semantics.
        """
        if strategy == ExecutionStrategy.ALL_SETTLED:
            return await asyncio.gather(*awaitables, return_exceptions=True)
        if strategy in (ExecutionStrategy.RACE, ExecutionStrategy.AS_COMPLETED):
            if strategy == ExecutionStrategy.RACE and not awaitables:
                raise ValueError("RACE requires at least one awaitable")
            # Validate the entire batch before taking ownership. In particular,
            # an asyncio Future from another loop cannot safely be joined here.
            loop = asyncio.get_running_loop()
            for awaitable in awaitables:
                if not inspect.isawaitable(awaitable):
                    raise TypeError("all inputs must be awaitable")
                if asyncio.isfuture(awaitable) and awaitable.get_loop() is not loop:
                    raise ValueError("future belongs to a different event loop")
            tasks: list[asyncio.Future[T]] = []
            unique: dict[int, asyncio.Future[T]] = {}
            try:
                for awaitable in awaitables:
                    key = id(awaitable)
                    if key not in unique:
                        task = asyncio.ensure_future(awaitable)
                        unique[key] = task
                        tasks.append(task)
                if strategy == ExecutionStrategy.RACE:
                    done, _ = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    # Deterministic tie-break for tasks observed done together.
                    winner = next(task for task in tasks if task in done)
                    return winner.result()
                results = []
                for completed in asyncio.as_completed(tasks):
                    results.append(await completed)
                return results
            finally:
                for owned in tasks:
                    if not owned.done() and not (
                        isinstance(owned, asyncio.Task) and owned.cancelling()
                    ):
                        owned.cancel()
                if tasks:
                    joined = asyncio.gather(*tasks, return_exceptions=True)
                    interrupted = False
                    while not joined.done():
                        try:
                            await asyncio.shield(joined)
                        except asyncio.CancelledError:
                            interrupted = True
                    # Retrieve all exceptions even when cleanup was interrupted.
                    joined.result()
                    if interrupted:
                        raise asyncio.CancelledError
        # Default: GATHER
        return list(await asyncio.gather(*awaitables))


__all__ = ["Parallel"]
