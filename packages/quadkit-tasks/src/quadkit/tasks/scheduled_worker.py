"""ScheduledWorker — QK-005.

A base class for services that need to run a cycle of work on a fixed interval.
Replaces the hand-rolled scheduling loops found across application modules with a
single, tested, framework-aware abstraction.

Usage::

    from quadkit.tasks.scheduled_worker import OnErrorPolicy, ScheduledWorker
    from quadkit.tasks.background_task_manager import BackgroundTaskManager

    class RetentionWorker(ScheduledWorker):
        interval_seconds = 3600.0

        async def run_cycle(self) -> None:
            await self._repo.delete_expired()

    # In your provider.boot():
    task_manager = await container.resolve(BackgroundTaskManager)
    worker = RetentionWorker(task_manager=task_manager)
    await worker.start()

    # In your provider.shutdown():
    await worker.stop()
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import inspect
import math
import random
from typing import cast

from quadkit.contracts.infra.tasks import OnErrorPolicy
from quadkit.logging import get_logger, safe_error_type
from quadkit.tasks.background_task_manager import BackgroundTaskManager

logger = get_logger(__name__)
_MAX_SECONDS = 365 * 24 * 60 * 60


def _duration(value: object, name: str, *, positive: bool = False) -> float:
    if type(value) not in (int, float):
        raise ValueError(
            f"{name} must be a finite {'positive' if positive else 'nonnegative'} duration no longer than one year"
        )
    number = cast("int | float", value)
    try:
        valid = (
            math.isfinite(number)
            and (number > 0 if positive else number >= 0)
            and number <= _MAX_SECONDS
        )
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(
            f"{name} must be a finite {'positive' if positive else 'nonnegative'} duration no longer than one year"
        )
    return float(number)


def _log(level: str, message: str, **fields: object) -> None:
    try:
        getattr(logger, level)(message, **fields)
    except Exception:  # noqa: BLE001 — telemetry must not alter lifecycle
        pass


class ScheduledWorker(ABC):
    """Periodic worker base class.

    Subclass and implement :meth:`run_cycle`.  The base class handles the
    scheduling loop, error policy, graceful shutdown, and task tracking via
    :class:`~quadkit.tasks.background_task_manager.BackgroundTaskManager`.

    Class-level defaults (override per subclass or via constructor)::

        class MyWorker(ScheduledWorker):
            interval_seconds = 60.0
            initial_delay_seconds = 0.0
            max_jitter_seconds = 0.0
            on_error_policy = OnErrorPolicy.LOG_AND_CONTINUE

    Constructor injection is the preferred way to customise at runtime::

        worker = MyWorker(
            task_manager=task_manager,
            interval_seconds=30.0,
            on_error_policy=OnErrorPolicy.BACKOFF,
        )
    """

    # -- Class-level defaults -----------------------------------------------

    #: Seconds to sleep between the end of one cycle and the start of the next.
    interval_seconds: float = 60.0

    #: Extra wait before the very first cycle.  Zero means start immediately.
    initial_delay_seconds: float = 0.0

    #: Upper bound for random jitter added to each sleep.  Zero disables jitter.
    max_jitter_seconds: float = 0.0

    #: What to do when :meth:`run_cycle` raises an exception.
    on_error_policy: OnErrorPolicy = OnErrorPolicy.LOG_AND_CONTINUE

    # -- Constructor --------------------------------------------------------

    def __init__(
        self,
        task_manager: BackgroundTaskManager,
        *,
        interval_seconds: float | None = None,
        initial_delay_seconds: float | None = None,
        max_jitter_seconds: float | None = None,
        on_error_policy: OnErrorPolicy | None = None,
    ) -> None:
        """Initialise the worker.

        Args:
            task_manager: Shared :class:`BackgroundTaskManager` that owns the
                task handle and participates in framework shutdown.
            interval_seconds: Override :attr:`interval_seconds`.
            initial_delay_seconds: Override :attr:`initial_delay_seconds`.
            max_jitter_seconds: Override :attr:`max_jitter_seconds`.
            on_error_policy: Override :attr:`on_error_policy`.
        """
        self._task_manager = task_manager

        if interval_seconds is not None:
            self.interval_seconds = interval_seconds
        if initial_delay_seconds is not None:
            self.initial_delay_seconds = initial_delay_seconds
        if max_jitter_seconds is not None:
            self.max_jitter_seconds = max_jitter_seconds
        if on_error_policy is not None:
            self.on_error_policy = on_error_policy

        self._stop_event: asyncio.Event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancel_requested_task: asyncio.Task[None] | None = None
        self._settings: tuple[float, float, float, OnErrorPolicy] | None = None

    # -- Public lifecycle ---------------------------------------------------

    def _check_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("scheduled worker is bound to a different event loop")
        return loop

    async def start(self) -> None:
        """Start or restart the worker, but not while a stop is in progress."""
        loop = self._check_loop()
        if self._task is not None and not self._task.done():
            if self._stop_event.is_set():
                raise RuntimeError("scheduled worker is stopping")
            _log("warning", "scheduled_worker.already_running")
            return

        interval = _duration(self.interval_seconds, "interval_seconds", positive=True)
        initial = _duration(self.initial_delay_seconds, "initial_delay_seconds")
        jitter = _duration(self.max_jitter_seconds, "max_jitter_seconds")
        if not isinstance(self.on_error_policy, OnErrorPolicy):
            raise TypeError("on_error_policy must be an OnErrorPolicy")
        self._settings = (interval, initial, jitter, self.on_error_policy)
        self._stop_event.clear()
        self._cancel_requested_task = None
        worker_name = f"scheduled_worker.{type(self).__name__}"
        coro = self._run_loop()
        try:
            task = self._task_manager.track_named(worker_name, coro)
        except BaseException:  # noqa: BLE001 — closes a coroutine that was created but never awaited
            if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                coro.close()
            raise
        self._task = task
        self._loop = loop
        _log("info", "worker_started")

    async def stop(self, grace_seconds: float = 2.0) -> None:
        """Signal stop, then cancel after the grace period and join the worker.

        Caller cancellation propagates without cancelling the worker again;
        the stop signal remains set and a later stop can join it. Cancellation
        of the worker is cooperative and its cleanup can delay this call.
        """
        grace = _duration(grace_seconds, "grace_seconds")
        self._check_loop()
        task = self._task
        if task is not None and task is asyncio.current_task():
            raise RuntimeError("a scheduled worker cannot stop itself")
        self._stop_event.set()
        if task is None or task.done():
            return

        done, _ = await asyncio.wait({task}, timeout=grace)
        if not done:
            if self._cancel_requested_task is not task:
                self._cancel_requested_task = task
                if not task.cancelling():
                    task.cancel()
            await asyncio.wait({task})
        # The task manager also observes failures, but consume them here for
        # deterministic behavior even if the manager callback has not run yet.
        if not task.cancelled():
            task.exception()
        _log("info", "worker_stopped")

    # -- Abstract interface -------------------------------------------------

    @abstractmethod
    async def run_cycle(self) -> None:
        """Override to implement one unit of periodic work.

        Called once per interval.  Must not swallow :class:`asyncio.CancelledError`.
        """

    # -- Internal loop ------------------------------------------------------

    async def _run_loop(self) -> None:
        """Main scheduling loop — runs until the stop event is set."""
        # Do not run user code before start() stores its task handle, including
        # under an eager task factory.
        await asyncio.sleep(0)
        assert self._settings is not None
        interval, initial, jitter, policy = self._settings
        if initial > 0:
            await self._interruptible_sleep(initial)
            if self._stop_event.is_set():
                return

        backoff_multiplier: float = 1.0

        while not self._stop_event.is_set():
            try:
                await self.run_cycle()
                backoff_multiplier = 1.0  # reset on success
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log(
                    "error",
                    "worker_cycle_error",
                    error_type=safe_error_type(exc),
                    policy=str(policy),
                )
                if policy is OnErrorPolicy.STOP:
                    return
                if policy is OnErrorPolicy.BACKOFF:
                    backoff_multiplier = min(backoff_multiplier * 2.0, 10.0)

            if self._stop_event.is_set():
                break

            sleep = interval * backoff_multiplier
            if jitter > 0:
                sleep += random.uniform(0, jitter)  # noqa: S311
            await self._interruptible_sleep(sleep)

    async def _interruptible_sleep(self, seconds: float) -> None:
        """Sleep for *seconds*, waking early if the stop event fires."""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass


__all__ = ["OnErrorPolicy", "ScheduledWorker"]
