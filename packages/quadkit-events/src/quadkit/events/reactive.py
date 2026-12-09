"""Bridges from the event subsystem into quadkit.reactive streams.

Cold streams replay the event store; hot streams catch up from the store
then tail ``StreamDispatcher`` live events. All imports from
``quadkit.reactive`` are the core layer — this module is the allowed
extension-to-core direction.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from typing import Any, cast

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.base import AbstractEventStore
from quadkit.events.streaming.dispatcher import StreamDispatcher
from quadkit.reactive import EventStream, Op, Stream
from quadkit.reactive.retry import RetryOptions, retry


def _require_cursor(store: AbstractEventStore, allow_unsafe: bool) -> None:
    if type(allow_unsafe) is not bool:
        raise ValueError("allow_unsafe_sequence_cursors must be a boolean")
    if (
        getattr(store, "sequence_cursor_commit_ordered", None) is False
        and not allow_unsafe
    ):
        raise EventStoreError(
            "Event store sequence cursor can skip events; "
            "set allow_unsafe_sequence_cursors=True only if event loss is acceptable"
        )


def _capture_types(event_types: list[str] | None) -> list[str] | None:
    if event_types is not None and (
        type(event_types) is not list
        or any(type(item) is not str or not item for item in event_types)
    ):
        raise ValueError("event_types must be a list of nonempty strings or None")
    return list(event_types) if event_types is not None else None


def from_store(
    store: AbstractEventStore,
    from_position: int = 0,
    event_types: list[str] | None = None,
    *,
    allow_unsafe_sequence_cursors: bool = False,
) -> EventStream[Event]:
    """Build a single-pass replay stream; known unsafe cursors require opt-in."""
    _require_cursor(store, allow_unsafe_sequence_cursors)
    if type(from_position) is not int or from_position < 0:
        raise ValueError("from_position must be a non-negative integer")
    types = _capture_types(event_types)

    async def _gen() -> AsyncIterator[Event]:
        _require_cursor(store, allow_unsafe_sequence_cursors)
        source = (
            store.stream_by_type(types, from_position=from_position)
            if types
            else store.stream_all(from_position=from_position)
        )
        try:
            async for event in source:
                yield event
        finally:
            close = getattr(source, "aclose", None)
            if close is not None:
                await close()

    return Stream(_gen())


class _BridgeBuffer:
    """Bound one bridge's queued items and wake blocked publishers on close."""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._items: deque[Event] = deque()
        self._condition = asyncio.Condition()
        self._closed = False
        self._error: BaseException | None = None

    async def put(self, event: Event) -> None:
        async with self._condition:
            await self._condition.wait_for(
                lambda: self._closed or len(self._items) < self._capacity
            )
            if self._closed:
                raise EventStoreError("Reactive event bridge is closed")
            self._items.append(event)
            self._condition.notify_all()

    async def get(self) -> Event:
        async with self._condition:
            await self._condition.wait_for(lambda: self._items or self._closed)
            if self._items:
                event = self._items.popleft()
                self._condition.notify_all()
                return event
            if self._error is not None:
                raise self._error
            raise EventStoreError("Reactive event bridge is closed")

    async def fail(self, error: BaseException) -> None:
        async with self._condition:
            if not self._closed:
                self._error = error
                self._closed = True
            self._condition.notify_all()

    async def close(self) -> None:
        async with self._condition:
            self._closed = True
            self._items.clear()
            self._condition.notify_all()


def from_bus(
    dispatcher: StreamDispatcher,
    event_store: AbstractEventStore,
    from_position: int = 0,
    event_types: list[str] | None = None,
    *,
    allow_unsafe_sequence_cursors: bool = False,
    buffer_capacity: int = 256,
) -> EventStream[Event]:
    """Build a single-pass catch-up/live stream with cleanup and error propagation.

    Registration begins on first iteration. Replay and live events can overlap,
    interleave and duplicate. A bounded buffer backpressures replay and live
    publishers. This is not an atomic or durable handoff.
    """
    _require_cursor(event_store, allow_unsafe_sequence_cursors)
    if type(from_position) is not int or from_position < 0:
        raise ValueError("from_position must be a non-negative integer")
    types = _capture_types(event_types)
    if type(buffer_capacity) is not int or buffer_capacity < 1:
        raise ValueError("buffer_capacity must be a positive integer")

    async def _gen() -> AsyncIterator[Event]:
        buffer = _BridgeBuffer(buffer_capacity)
        subscription_id: str | None = None
        active = True

        async def handler(event: Event) -> None:
            await buffer.put(event)

        async def start() -> None:
            nonlocal subscription_id, active
            try:
                subscription_id = await dispatcher.subscribe_catchup(
                    handler,
                    event_store,
                    from_position=from_position,
                    event_types=types,
                    allow_unsafe_sequence_cursors=allow_unsafe_sequence_cursors,
                )
            except (Exception, asyncio.CancelledError) as exc:
                if active:
                    active = False
                    await buffer.fail(exc)

        task = asyncio.create_task(start())
        try:
            while True:
                yield await buffer.get()
        finally:
            active = False
            await buffer.close()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if subscription_id is not None:
                dispatcher.unsubscribe(subscription_id)

    return Stream(_gen())


def retry_with_resilience(policy: Any) -> Op[Event, Event]:
    """Bridge a resilience policy into the core ``retry`` operator.

    Args:
        policy: A resilience retry policy exposing ``should_retry(error)``.

    Returns:
        A core-compatible retry operator.
    """
    return cast(
        "Callable[[EventStream[Event]], EventStream[Event]]",
        retry(
            RetryOptions(
                max_attempts=int(getattr(policy, "max_attempts", 3)),
                should_retry=getattr(policy, "should_retry", None),
            )
        ),
    )
