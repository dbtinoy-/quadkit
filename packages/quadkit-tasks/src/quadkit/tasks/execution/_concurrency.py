"""Task worker lifecycle and concurrency helpers."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any, cast

from quadkit.concurrency.task_utils import create_tracked_task
from quadkit.logging import safe_error_type
from quadkit.result import Err, Ok

if TYPE_CHECKING:
    from quadkit.contracts.core import TaskManagerProtocol
    from quadkit.contracts.infra.tasks import TaskQueueProtocol
    from quadkit.tasks.models.job import JobProtocol


class WorkerConcurrencyMixin:
    if TYPE_CHECKING:
        running: bool
        _draining: bool
        _task: asyncio.Task[Any] | None
        _task_manager: TaskManagerProtocol | None
        _background_tasks: set[asyncio.Task[Any]]
        current_job: JobProtocol | None
        queue: TaskQueueProtocol
        logger: Any

        async def _execute_job(self, job: JobProtocol) -> Any: ...

    async def start(self) -> None:
        self._draining = False
        self.running = True
        if self._task_manager is not None:
            self._task = self._task_manager.create_critical_task(
                self._work_loop(),
                name="task_worker",
            )
        else:
            self._task = create_tracked_task(
                self._work_loop(),
                self._background_tasks,
                name="task_worker_loop",
            )
        self.logger.info("worker.started")

    async def stop(self, drain: bool = False, timeout: float | None = 30.0) -> None:
        if drain:
            self._draining = True
            self.logger.info("worker.drain_started")

            if self.current_job is not None or self._delivery_active:
                try:
                    await asyncio.wait_for(
                        self._wait_for_current_job(), timeout=timeout
                    )
                except TimeoutError:
                    self.logger.warning("worker.drain_timeout")

        self.running = False

        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

        self.logger.info("worker.stopped")

    async def _wait_for_current_job(self) -> None:
        while self.current_job is not None or self._delivery_active:
            await asyncio.sleep(0.1)

    async def _requeue_interrupted(self, task_id: str) -> None:
        """Best effort only; timeout requires a cancellation-cooperative backend.

        The requeue port is ``nack(...) -> None``, so ``None`` is the only
        success shape. A backend that returns anything else has not confirmed
        the requeue, and reporting that as success would let an operator
        believe a cancelled delivery is back on the queue when it is not --
        the same unknown-outcome distinction the ack path enforces. Raise
        rather than return so the single handler below logs it.

        Every path that requeues a delivery lands on this one event. A second
        name for the same operator question is how a dashboard ends up querying
        the wrong one, so a new requeue site reports ``worker_requeue_failed``
        until there is a reason to split them. The work loop must not block
        here, hence the timeout.
        """
        try:
            outcome: Any = await asyncio.wait_for(
                self.queue.nack(task_id, requeue=True),
                timeout=5.0,
            )
            if outcome is not None:
                raise RuntimeError("Queue requeue outcome is unknown")
        except Exception as exc:  # noqa: BLE001 - preserve original failure/cancellation
            self.logger.error("worker_requeue_failed", error_type=safe_error_type(exc))

    async def _process_delivery(self, task: Any | None = None) -> bool:
        """Receive and settle one delivery, including it in graceful drain.

        *task* lets a test drive one specific delivery through settlement; the
        worker loop passes nothing and this method dequeues. Either way the
        whole receive/settle window is marked ``_delivery_active`` so
        ``stop(drain=True)`` waits for acknowledgement, not just the handler:
        a dequeue already in progress is part of the drain, because the
        delivery it returns must still be settled rather than abandoned.
        """
        self._delivery_active = True
        try:
            if task is None:
                task = await self.queue.dequeue()
            if not task:
                return False
            try:
                job = task.to_job() if hasattr(task, "to_job") else task
                result = await self._execute_job(job)
                # A malformed worker result cannot settle the delivery as done:
                # anything that is neither Ok nor Err means the outcome is
                # unknown, so the backend is asked to retry instead.
                if not isinstance(result, (Ok, Err)):
                    raise TypeError("Invalid worker execution result")
            except asyncio.CancelledError:
                await self._requeue_interrupted(task.id)
                raise
            except Exception:  # noqa: BLE001 - execution or failure handling did not complete; requeue and re-raise
                # Execution or failure handling did not complete; let the
                # backend retry rather than acknowledge an uncertain job.
                await self._requeue_interrupted(task.id)
                raise
            # Settle the delivery once execution and failure routing both
            # finished. This branch acks even on Err, deliberately: the failed
            # job has already been written to the DLQ and the result store, and
            # every non-Postgres backend treats ack and nack(requeue=False) as
            # the same operation. On Postgres they differ -- ack deletes the
            # row, nack(requeue=False) leaves an unenumerated, unpruned
            # status='failed' row -- and the published contract
            # (queue.py: "If False, discard the task permanently") describes
            # what nack(requeue=False) does not do. Base's
            # nack(requeue=False) was reviewed and replaced by agreement.
            #
            # The acknowledgement return value is checked: ``None`` is the
            # documented success shape on every backend that implements this
            # port, and any other result means the broker's answer is unknown.
            #
            # Deliberately not followed by a nack. GUIDE.md states the rule
            # this encodes -- "An ack or nack failure has an unknown outcome" --
            # and a malformed or failed ack may have *committed*, so requeuing
            # here could duplicate a job that already completed. The contract
            # tells callers not to assume redelivery is safe, so the honest
            # action is to report the unknown outcome and let the queue's own
            # lease or an operator reconcile it.
            acknowledgement: Any = await cast("Any", self.queue).ack(task.id)
            if acknowledgement is not None:
                raise RuntimeError("Queue acknowledgement outcome is unknown")
            return True
        finally:
            self._delivery_active = False

    async def _work_loop(self) -> None:
        while self.running:
            if self._draining and self.current_job is None:
                self.logger.info("worker.drain_completed")
                break

            try:
                if not await self._process_delivery():
                    await asyncio.sleep(0.5 if self._draining else 1.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # The worker loop must stay alive on unexpected handler/queue
                # failures; otherwise one surprising runtime error can kill the
                # entire worker process until an external supervisor restarts it.
                self.logger.error(
                    "worker_loop.unexpected_error",
                    error_type=safe_error_type(exc),
                )
                await asyncio.sleep(1)


__all__ = ["WorkerConcurrencyMixin"]
