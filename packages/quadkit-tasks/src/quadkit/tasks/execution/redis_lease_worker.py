"""One-at-a-time handler runner for the opt-in Redis receipt lease queue.

Receipts fence queue settlement, never external handler effects. This is not
TaskWorker, and does not use TaskQueueProtocol, middleware or the legacy DLQ.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
from typing import TYPE_CHECKING, Any

from quadkit.tasks.backends.redis_lease import RedisLeaseDelivery, RedisLeaseQueue

if TYPE_CHECKING:
    from asyncio import AbstractEventLoop

__all__ = [
    "RedisLeaseHandlerError",
    "RedisLeaseLostError",
    "RedisLeaseWorker",
    "RedisLeaseWorkerError",
]


class RedisLeaseWorkerError(RuntimeError):
    """A worker operation failed; inspect/reconcile possible effects."""


class RedisLeaseLostError(RedisLeaseWorkerError):
    """The lease was lost or its renewal outcome is unknown."""


class RedisLeaseHandlerError(RedisLeaseWorkerError):
    """The handler failed or did not complete the declared contract."""


def _milliseconds(value: object, name: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return value


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


class RedisLeaseWorker:
    """Run one delivery with periodic renewal and receipt-checked ack.

    The async handler must return None after it finishes. Handler failures,
    lost leases and cancellation do not explicitly release the delivery: it can
    be claimed after expiry. Only one ``run_once`` per instance is allowed.
    """

    def __init__(
        self,
        queue: RedisLeaseQueue,
        handler: Callable[[RedisLeaseDelivery], Awaitable[None]],
        *,
        lease_ms: int = 30_000,
        renew_interval_ms: int = 10_000,
        renew_timeout_ms: int = 5_000,
    ) -> None:
        if type(queue) is not RedisLeaseQueue:
            raise TypeError("queue must be a RedisLeaseQueue")
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._lease_ms = _milliseconds(lease_ms, "lease_ms", 86_400_000)
        self._interval_ms = _milliseconds(
            renew_interval_ms, "renew_interval_ms", self._lease_ms
        )
        self._timeout_ms = _milliseconds(
            renew_timeout_ms, "renew_timeout_ms", self._lease_ms
        )
        if self._interval_ms + self._timeout_ms >= self._lease_ms:
            raise ValueError("renew interval plus timeout must be shorter than lease")
        self._queue = queue
        self._handler = handler
        self._active = False
        self._loop: AbstractEventLoop | None = None

    async def _renew(
        self, delivery: RedisLeaseDelivery, children: list[asyncio.Task[Any]]
    ) -> None:
        # wait_for() can accept a late return from a coroutine that suppresses
        # cancellation. Track the renewal separately and fail closed at the
        # monotonic deadline, even if the Redis operation later commits.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_ms / 1000
        try:
            renewal = self._task(
                self._queue.renew(
                    delivery.task_id, delivery.receipt, lease_ms=self._lease_ms
                )
            )
            children.append(renewal)
            try:
                done, _ = await asyncio.wait(
                    (renewal,), timeout=max(0.0, deadline - loop.time())
                )
                if not done or loop.time() >= deadline:
                    raise RedisLeaseLostError(
                        "Lease renewal timed out; outcome unknown"
                    )
                _raise_if_cancelling()
                if renewal.cancelled() or renewal.cancelling():
                    raise RedisLeaseLostError(
                        "Lease renewal cancelled; outcome unknown"
                    )
                result = renewal.result()
            finally:
                if renewal.done():
                    children.remove(renewal)
                    # Retrieve a late failure even if timeout or cancellation won.
                    if not renewal.cancelled():
                        renewal.exception()
        except RedisLeaseLostError:
            raise
        except Exception:  # noqa: BLE001 — failure may follow renewal and can contain data
            _raise_if_cancelling()
            raise RedisLeaseLostError("Lease renewal failed; outcome unknown") from None
        if type(result) is not int or result <= 0:
            raise RedisLeaseLostError("Lease lost or renewal unconfirmed")

    async def _heartbeat(
        self,
        delivery: RedisLeaseDelivery,
        stop: asyncio.Event,
        children: list[asyncio.Task[Any]],
    ) -> None:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval_ms / 1000)
                return
            except TimeoutError:
                pass
            await self._renew(delivery, children)

    async def _invoke(self, delivery: RedisLeaseDelivery) -> None:
        try:
            result: Any = self._handler(delivery)
            if not inspect.isawaitable(result):
                raise TypeError("Handler must be asynchronous")
            result = await result
            _raise_if_cancelling()
            if result is not None:
                raise TypeError("Handler must return None")
        except Exception:  # noqa: BLE001 — handler exceptions may contain private data
            _raise_if_cancelling()
            raise RedisLeaseHandlerError("Lease handler failed") from None

    @staticmethod
    def _task(coro: Any) -> asyncio.Task[Any]:
        try:
            return asyncio.create_task(coro)
        except BaseException:  # noqa: BLE001 — closes a coroutine that was created but never awaited
            if inspect.iscoroutine(coro):
                coro.close()
            raise

    async def run_once(self) -> bool:
        """Handle and acknowledge one delivery, or return False if none is ready.

        Raises on handler, lease or settlement failure. Cancellation propagates;
        claim and acknowledgement outcomes may already be committed.
        """
        _raise_if_cancelling()
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RedisLeaseWorkerError(
                "Lease worker is bound to a different event loop"
            )
        if self._active:
            raise RedisLeaseWorkerError("Lease worker is already active")
        self._loop = loop
        self._active = True
        children: list[asyncio.Task[Any]] = []
        try:
            try:
                delivery = await self._queue.claim(lease_ms=self._lease_ms)
                _raise_if_cancelling()
            except Exception:  # noqa: BLE001 — claim may have committed
                _raise_if_cancelling()
                raise RedisLeaseWorkerError(
                    "Lease claim failed; outcome unknown"
                ) from None
            if delivery is None:
                return False
            if type(delivery) is not RedisLeaseDelivery:
                raise RedisLeaseWorkerError("Invalid lease delivery; outcome unknown")
            # Reject a receipt already expired when Redis processes this renewal.
            # A delayed response or later expiry cannot fence handler effects.
            await self._renew(delivery, children)
            _raise_if_cancelling()
            stop = asyncio.Event()
            try:
                handler_task = self._task(self._invoke(delivery))
                children.append(handler_task)
                heartbeat = self._task(self._heartbeat(delivery, stop, children))
                children.append(heartbeat)
            except Exception:  # noqa: BLE001 — task factories can expose private data
                _raise_if_cancelling()
                raise RedisLeaseWorkerError(
                    "Could not start lease delivery; outcome unknown"
                ) from None
            done, _ = await asyncio.wait(
                (handler_task, heartbeat), return_when=asyncio.FIRST_COMPLETED
            )
            _raise_if_cancelling()
            if heartbeat in done:
                heartbeat.result()
                raise RedisLeaseLostError("Lease renewal stopped unexpectedly")
            handler_task.result()
            stop.set()
            await asyncio.shield(heartbeat)
            _raise_if_cancelling()
            try:
                ack = await self._queue.ack(delivery.task_id, delivery.receipt)
                _raise_if_cancelling()
            except Exception:  # noqa: BLE001 — acknowledgement may have committed
                _raise_if_cancelling()
                raise RedisLeaseWorkerError(
                    "Lease acknowledgement failed; outcome unknown"
                ) from None
            if type(ack) is not bool:
                raise RedisLeaseWorkerError(
                    "Invalid lease acknowledgement; outcome unknown"
                )
            if not ack:
                raise RedisLeaseLostError("Lease lost before acknowledgement")
            return True
        finally:
            try:
                for task in children:
                    if not task.done() and not task.cancelling():
                        task.cancel()
                if children:
                    joined = asyncio.gather(*children, return_exceptions=True)
                    interrupted = False
                    while not joined.done():
                        try:
                            await asyncio.shield(joined)
                        except asyncio.CancelledError:
                            interrupted = True
                    joined.result()
                    if interrupted:
                        raise asyncio.CancelledError
            finally:
                self._active = False
