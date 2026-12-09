"""In-process admission and owned-background-task shutdown for saga runners."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar, Token
from typing import Any

_active_runners: ContextVar[frozenset[object]] = ContextVar(
    "quadkit_saga_active_runners", default=frozenset()
)


class SagaLifecycle:
    """Own background task shutdown without cancelling caller-owned operations."""

    def __init__(self, background: set[asyncio.Task[Any]]) -> None:
        self._background = background
        self._operations: dict[asyncio.Future[None], asyncio.Task[Any]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closing = False
        self._closed = False
        self._cancel_requested = False
        self._cancelled_tasks: set[asyncio.Task[Any]] = set()
        self._drain_task: asyncio.Task[None] | None = None

    def _bind(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("Saga runner is bound to a different event loop")
        self._loop = loop

    def begin(self) -> tuple[asyncio.Future[None], Token[frozenset[object]]]:
        """Reserve an admission or caller-owned recovery until finish()."""
        self._bind()
        if self._closing:
            raise RuntimeError("Saga runner is closing or closed")
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("Saga operation requires an asyncio task")
        token: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._operations[token] = owner
        context = _active_runners.set(_active_runners.get() | {self})
        return token, context

    def finish(
        self, reservation: tuple[asyncio.Future[None], Token[frozenset[object]]]
    ) -> None:
        """Release a reservation, waking any shutdown waiter."""
        token, context = reservation
        _active_runners.reset(context)
        self._operations.pop(token)
        if not token.done():
            token.set_result(None)

    def track(self, task: asyncio.Task[Any]) -> None:
        """Observe a task already added to the runner's tracked set."""
        if self._cancel_requested:
            self._cancel_one(task)

    def _cancel_one(self, task: asyncio.Task[Any]) -> None:
        if task.done() or task in self._cancelled_tasks:
            return
        self._cancelled_tasks.add(task)
        if not task.cancelling():
            task.cancel()

    def _cancel_background(self) -> None:
        for task in tuple(self._background):
            self._cancel_one(task)

    async def _drain(self) -> None:
        while self._operations or self._background:
            if self._cancel_requested:
                self._cancel_background()
            pending = [*self._operations, *self._background]
            if pending:
                await asyncio.gather(
                    *(asyncio.shield(item) for item in pending), return_exceptions=True
                )
            # Done callbacks might not yet have removed completed background tasks.
            self._background.difference_update(
                task for task in tuple(self._background) if task.done()
            )
        self._cancelled_tasks.clear()
        self._closed = True

    async def close(self, *, cancel: bool) -> None:
        """Close admission and await all local work; optionally cancel owned tasks."""
        self._bind()
        if type(cancel) is not bool:
            raise ValueError("cancel must be a boolean")
        current = asyncio.current_task()
        if (
            self in _active_runners.get()
            or current in self._background
            or current in self._operations.values()
        ):
            raise RuntimeError("Saga operation cannot close its own runner")
        if self._closed:
            return
        self._closing = True
        if cancel:
            self._cancel_requested = True
            self._cancel_background()
        if self._drain_task is None or self._drain_task.done():
            coro = self._drain()
            try:
                self._drain_task = asyncio.create_task(coro)
            except BaseException:  # noqa: BLE001 — the coroutine never started; closing it keeps asyncio from warning
                coro.close()
                raise
        await asyncio.shield(self._drain_task)
