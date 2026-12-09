"""Bounded async channel for internal event bus use.

Provides a stdlib-only backpressure channel that satisfies
:class:`~quadkit.contracts.core.concurrency_protocols.ChannelProtocol`
without importing from any other extension package.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class _EventChannel(Generic[T]):
    """Bounded async channel backed by a deque and :class:`asyncio.Condition`.

    Implements the interface expected by :class:`~quadkit.events.buses.event.EventBus`
    — ``send``, ``receiver()`` context manager, ``is_empty``, and ``close``.
    Context-variable propagation is intentionally omitted here; OTel span
    continuity across the channel is provided by the higher-level bus code.

    Args:
        capacity: Maximum queue depth.  ``0`` means unbounded.
    """

    def __init__(self, capacity: int = 0) -> None:
        self.capacity = capacity
        self._queue: deque[T] = deque()
        self._closed = False
        self._condition = asyncio.Condition()

    # ------------------------------------------------------------------
    # ChannelProtocol surface
    # ------------------------------------------------------------------

    async def send(self, item: T) -> None:
        """Enqueue *item*, blocking if the channel is at capacity.

        Args:
            item: The item to send.

        Raises:
            RuntimeError: If the channel has been closed.
        """
        async with self._condition:
            while (
                not self._closed
                and self.capacity > 0
                and len(self._queue) >= self.capacity
            ):
                await self._condition.wait()
            if self._closed:
                raise RuntimeError("Cannot send to a closed channel")
            self._queue.append(item)
            self._condition.notify_all()

    async def receive(self) -> T:
        """Receive the next accepted item, or stop once closed and drained."""
        async with self._condition:
            while not self._queue:
                if self._closed:
                    raise StopAsyncIteration
                await self._condition.wait()
            item = self._queue.popleft()
            self._condition.notify_all()
            return item

    async def close(self) -> None:
        """Reject new sends, wake blocked waiters and retain accepted items."""
        async with self._condition:
            self._closed = True
            self._condition.notify_all()

    @property
    def closed(self) -> bool:
        """``True`` once :meth:`close` has been called."""
        return self._closed

    # ------------------------------------------------------------------
    # Additional helpers used by EventBus
    # ------------------------------------------------------------------

    @property
    def is_empty(self) -> bool:
        """``True`` when no items are currently queued."""
        return not self._queue

    @property
    def is_closed(self) -> bool:
        """Alias for :attr:`closed`."""
        return self._closed

    # ------------------------------------------------------------------
    # Async iteration / context manager helpers
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def receiver(self) -> Any:
        """Async context manager yielding ``self`` as an async iterable."""
        yield self

    def __aiter__(self) -> _EventChannel[T]:
        return self

    async def __anext__(self) -> T:
        """Return the next item; raise :exc:`StopAsyncIteration` when closed and empty."""
        return await self.receive()


__all__ = ["_EventChannel"]
