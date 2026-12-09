"""BackgroundTaskManager — QK-006.

A container-injectable service for tracking fire-and-go async tasks so that
every background task handle is stored (preventing GC) and so that
``shutdown()`` can cancel them all in an orderly way during framework stop.

Usage::

    class MyService:
        def __init__(self, task_manager: BackgroundTaskManager) -> None:
            self._tasks = task_manager

        async def do_something_in_background(self) -> None:
            self._tasks.track(self._worker())

        async def do_named_work(self) -> None:
            self._tasks.track_named("my-named-job", self._named_worker())

    # In your Provider.shutdown():
    await task_manager.shutdown(timeout=30.0)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import inspect
import math
from typing import TypeVar

from quadkit.contracts.infra.tasks import TaskManagerProtocol
from quadkit.logging import get_logger, safe_error_type

logger = get_logger(__name__)

T = TypeVar("T")


class BackgroundTaskManager(TaskManagerProtocol):
    """Tracks and shuts down background asyncio tasks.

    Implements :class:`~quadkit.contracts.infra.tasks.TaskManagerProtocol`.
    Inject as a ``singleton`` from any DI provider. Call ``shutdown()``
    during application stop to close admission and cancel in-flight tasks.
    The manager cannot be restarted after shutdown.

    Example::

        manager = BackgroundTaskManager()
        task = manager.track(some_coroutine())
        # … later …
        await manager.shutdown(timeout=30.0)
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[object]] = set()
        self._closed = False
        self._shutdown_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def track(self, coro: Awaitable[T]) -> asyncio.Task[T]:
        """Schedule *coro* as an asyncio task and track the handle.

        The task is removed from the tracked set automatically via a
        ``done_callback`` so completed tasks don't accumulate.

        Args:
            coro: Awaitable to wrap. Do not reuse a coroutine owned by another task.

        Returns:
            The created :class:`asyncio.Task`.
        """
        return self._track(coro)

    def track_named(self, name: str, coro: Awaitable[T]) -> asyncio.Task[T]:
        """Schedule an awaitable with a task name, omitted from logs."""
        return self._track(coro, name=name)

    def _track(
        self, awaitable: Awaitable[T], *, name: str | None = None
    ) -> asyncio.Task[T]:
        if self._closed:
            # Close a freshly supplied coroutine to avoid an unawaited-coroutine
            # warning. Futures and other awaitables remain owned by the caller.
            if (
                inspect.iscoroutine(awaitable)
                and inspect.getcoroutinestate(awaitable) == inspect.CORO_CREATED
            ):
                awaitable.close()
            raise RuntimeError("background task manager is shut down")

        async def await_value() -> T:
            return await awaitable

        if inspect.iscoroutine(awaitable):
            task: asyncio.Task[T] = asyncio.create_task(awaitable, name=name)
        else:
            task = asyncio.create_task(await_value(), name=name)
        self._register(task)
        return task

    @property
    def pending_count(self) -> int:
        """Number of tasks that have not yet completed."""
        return sum(not task.done() for task in self._tasks)

    async def shutdown(self, timeout: float = 30.0) -> None:
        """Cancel all pending tracked tasks and await them.

        Admission closes permanently when shutdown starts. Concurrent shutdown
        calls serialize within their own timeout. Tasks that ignore cancellation
        can continue after a timeout; later shutdown calls may cancel them again.
        Managed tasks cannot shut down their own manager. A count-only warning
        is emitted if tasks remain; task names are never logged.

        Args:
            timeout: Total seconds for lock acquisition and task completion.
                Default 30 seconds.
        """
        if type(timeout) not in (int, float) or timeout < 0:
            raise ValueError("timeout must be a finite nonnegative number")
        try:
            finite = math.isfinite(timeout)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("timeout must be a finite nonnegative number")
        if asyncio.current_task() in self._tasks:
            raise RuntimeError("a managed task cannot shut down its own manager")

        # Close admission before waiting for the lock, even if another caller
        # is already shutting down. No await separates this from registration.
        self._closed = True
        deadline = asyncio.get_running_loop().time() + timeout
        acquired = False
        try:
            if self._shutdown_lock.locked():
                try:
                    async with asyncio.timeout(timeout):
                        await self._shutdown_lock.acquire()
                        acquired = True
                except TimeoutError:
                    logger.warning(
                        "background_task_manager.shutdown_timeout",
                        timed_out=self.pending_count,
                        timeout=timeout,
                    )
                    return
            else:
                await self._shutdown_lock.acquire()
                acquired = True

            pending = [task for task in self._tasks if not task.done()]
            if not pending:
                logger.debug("background_task_manager.shutdown_noop")
                return

            logger.info("background_task_manager.shutdown_start", pending=len(pending))
            for task in pending:
                task.cancel()
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            done, still_running = await asyncio.wait(pending, timeout=remaining)
            if still_running:
                logger.warning(
                    "background_task_manager.shutdown_timeout",
                    timed_out=len(still_running),
                    timeout=timeout,
                )
            logger.info(
                "background_task_manager.shutdown_complete",
                completed=len(done),
                timed_out=len(still_running),
            )
        finally:
            if acquired:
                self._shutdown_lock.release()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _register(self, task: asyncio.Task[object]) -> None:
        """Store task handle and register cleanup/exception callbacks."""
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_log_task_exception)


def _log_task_exception(task: asyncio.Task[object]) -> None:
    """Done-callback: log unhandled exceptions from background tasks."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "background_task_manager.task_failed",
            error_type=safe_error_type(exc),
        )


__all__ = ["BackgroundTaskManager"]
