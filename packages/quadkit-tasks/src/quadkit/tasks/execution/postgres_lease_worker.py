"""One-at-a-time runner for the opt-in PostgreSQL receipt lease queue.

Receipt checks fence queue transitions, not handler effects. This does not use
TaskWorker, TaskQueueProtocol, middleware, scheduler, retries or the legacy DLQ.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
import inspect
from typing import TYPE_CHECKING, Any
from uuid import UUID

from quadkit.tasks.backends.postgres_lease import (
    PostgresLeaseDelivery,
    PostgresLeaseQueue,
)

if TYPE_CHECKING:
    from asyncio import AbstractEventLoop

__all__ = [
    "PostgresLeaseHandlerError",
    "PostgresLeaseLostError",
    "PostgresLeaseWorker",
    "PostgresLeaseWorkerError",
]


class PostgresLeaseWorkerError(RuntimeError):
    """A worker operation failed; reconcile possible committed effects."""


class PostgresLeaseLostError(PostgresLeaseWorkerError):
    """Lease ownership or renewal could not be confirmed."""


class PostgresLeaseHandlerError(PostgresLeaseWorkerError):
    """The handler failed or did not return the expected result."""


def _milliseconds(value: object, name: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return value


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


class PostgresLeaseWorker:
    """Run one handler with periodic renewal and deadline-sensitive settlement.

    Use a dedicated queue instance and connection for this worker. The handler
    must return None and must not settle the receipt itself. Failures leave the
    task for independent reconciliation and eventual expiry; no automatic retry
    or effect fencing is provided. Only one run at a time is allowed.
    """

    def __init__(
        self,
        queue: PostgresLeaseQueue,
        handler: Callable[[PostgresLeaseDelivery], Awaitable[None]],
        *,
        lease_ms: int = 30_000,
        renew_interval_ms: int = 10_000,
        renew_timeout_ms: int = 5_000,
    ) -> None:
        if type(queue) is not PostgresLeaseQueue:
            raise TypeError("queue must be a PostgresLeaseQueue")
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

    @staticmethod
    def _task(coro: Any) -> asyncio.Task[Any]:
        try:
            return asyncio.create_task(coro)
        except BaseException:  # noqa: BLE001 — closes a coroutine that was created but never awaited
            if inspect.iscoroutine(coro):
                coro.close()
            raise

    async def _renew(
        self, delivery: PostgresLeaseDelivery, children: list[asyncio.Task[Any]]
    ) -> PostgresLeaseDelivery:
        # wait_for can accept a late cancellation-suppressing response; reject
        # even a committed renewal once this monotonic deadline has elapsed.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_ms / 1000
        try:
            renewal = self._task(self._queue.renew(delivery, lease_ms=self._lease_ms))
            children.append(renewal)
            try:
                done, _ = await asyncio.wait(
                    (renewal,), timeout=max(0.0, deadline - loop.time())
                )
                if not done or loop.time() >= deadline:
                    raise PostgresLeaseLostError(
                        "Lease renewal timed out; outcome unknown"
                    )
                _raise_if_cancelling()
                if renewal.cancelled() or renewal.cancelling():
                    raise PostgresLeaseLostError(
                        "Lease renewal cancelled; outcome unknown"
                    )
                result = renewal.result()
            finally:
                if renewal.done():
                    children.remove(renewal)
                    if not renewal.cancelled():
                        renewal.exception()
        except PostgresLeaseLostError:
            raise
        except Exception:  # noqa: BLE001 — renewal can commit and contain private data
            _raise_if_cancelling()
            raise PostgresLeaseLostError(
                "Lease renewal failed; outcome unknown"
            ) from None
        try:
            self._queue._delivery(result)
            if (
                type(result) is not PostgresLeaseDelivery
                or result.queue_id != delivery.queue_id
                or result.task_id != delivery.task_id
                or result.claim_id != delivery.claim_id
                or result.generation != delivery.generation
                or type(result.priority) is not int
                or result.priority != delivery.priority
                or type(result.payload) is not dict
                or result.payload != delivery.payload
                or result.deadline <= delivery.deadline
            ):
                raise ValueError("Invalid renewed receipt")
            return result
        except Exception:  # noqa: BLE001 — malformed receipts can contain private data
            _raise_if_cancelling()
            raise PostgresLeaseLostError("Lease lost or renewal unconfirmed") from None

    async def _heartbeat(
        self,
        current: list[PostgresLeaseDelivery],
        stop: asyncio.Event,
        children: list[asyncio.Task[Any]],
    ) -> None:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval_ms / 1000)
                return
            except TimeoutError:
                pass
            current[0] = await self._renew(current[0], children)

    async def _invoke(self, delivery: PostgresLeaseDelivery) -> None:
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
            raise PostgresLeaseHandlerError("Lease handler failed") from None

    async def run_once(self, claim_id: UUID) -> bool:
        """Handle one task or return False; persist a fresh UUID4 before calling.

        Claim/renew/ack can commit before an error or cancellation. Reconcile
        using the persisted claim ID and independent effect records.
        """
        if type(claim_id) is not UUID or claim_id.version != 4:
            raise ValueError("claim_id must be a UUID version 4")
        _raise_if_cancelling()
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise PostgresLeaseWorkerError(
                "Lease worker is bound to a different event loop"
            )
        if self._active:
            raise PostgresLeaseWorkerError("Lease worker is already active")
        self._loop = loop
        self._active = True
        children: list[asyncio.Task[Any]] = []
        try:
            try:
                delivery = await self._queue.claim(claim_id, lease_ms=self._lease_ms)
                _raise_if_cancelling()
            except Exception:  # noqa: BLE001 — claim may have committed
                _raise_if_cancelling()
                raise PostgresLeaseWorkerError(
                    "Lease claim failed; outcome unknown"
                ) from None
            if delivery is None:
                return False
            if (
                type(delivery) is not PostgresLeaseDelivery
                or delivery.claim_id != claim_id
            ):
                raise PostgresLeaseWorkerError(
                    "Invalid lease delivery; outcome unknown"
                )
            current = [await self._renew(delivery, children)]
            _raise_if_cancelling()
            stop = asyncio.Event()
            try:
                handler_task = self._task(self._invoke(deepcopy(current[0])))
                children.append(handler_task)
                heartbeat = self._task(self._heartbeat(current, stop, children))
                children.append(heartbeat)
            except Exception:  # noqa: BLE001 — task factories may expose private data
                _raise_if_cancelling()
                raise PostgresLeaseWorkerError(
                    "Could not start lease delivery; outcome unknown"
                ) from None
            done, _ = await asyncio.wait(
                (handler_task, heartbeat), return_when=asyncio.FIRST_COMPLETED
            )
            _raise_if_cancelling()
            if heartbeat in done:
                heartbeat.result()
                raise PostgresLeaseLostError("Lease renewal stopped unexpectedly")
            handler_task.result()
            stop.set()
            await asyncio.shield(heartbeat)
            _raise_if_cancelling()
            try:
                ack = await self._queue.ack(current[0])
                _raise_if_cancelling()
            except Exception:  # noqa: BLE001 — acknowledgement may already have committed
                _raise_if_cancelling()
                raise PostgresLeaseWorkerError(
                    "Lease acknowledgement failed; outcome unknown"
                ) from None
            if type(ack) is not bool:
                raise PostgresLeaseWorkerError(
                    "Invalid lease acknowledgement; outcome unknown"
                )
            if not ack:
                raise PostgresLeaseLostError("Lease lost before acknowledgement")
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
