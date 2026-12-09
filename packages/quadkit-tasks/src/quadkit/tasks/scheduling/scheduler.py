"""Task scheduler for cron-like job scheduling

This module provides the TaskScheduler for managing scheduled jobs.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
import time
from typing import TYPE_CHECKING
import uuid

from quadkit.logging import get_logger, safe_error_type
from quadkit.result import Err, Ok
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.scheduling.cron import CronExpression
from quadkit.tasks.scheduling.dependency_resolver import DependencyResolver
from quadkit.tasks.scheduling.templates import JobTemplateProtocol
from quadkit.tasks.scheduling.validation import validate_schedule, validate_template

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from quadkit.contracts.infra.tasks import TaskQueueError
    from quadkit.result import Result
    from quadkit.tasks.scheduling.persistence import SchedulerStore

logger = get_logger(__name__)


@dataclass
class ScheduledJob:
    """Represents a scheduled job with cron expression

    Attributes:
        job_template: Template for creating job instances
        cron_expression: Cron expression string
        next_run: Unix timestamp of next execution
        enabled: Whether job is enabled for execution
    """

    job_template: JobTemplateProtocol
    cron_expression: str
    next_run: float
    enabled: bool = True

    def calculate_next_run(self) -> float:
        """Calculate the next run time based on cron expression

        Returns:
            Unix timestamp of next execution
        """
        cron = CronExpression(self.cron_expression)
        return cron.get_next()


class TaskScheduler:
    """Task scheduler for cron-like job scheduling

    TaskScheduler manages periodic job execution using cron expressions.
    Jobs are checked at regular intervals and enqueued when due.

    Example:
        ```python
        scheduler = TaskScheduler()

        # Schedule job
        template = JobTemplateProtocol(name="cleanup", args=())
        await scheduler.schedule_job(template, "0 0 * * *")  # Daily at midnight

        # Start scheduler
        await scheduler.start_scheduler(queue.enqueue)
        ```
    """

    def __init__(
        self,
        check_interval: float = 60.0,
        store: SchedulerStore | None = None,
    ):
        """Initialize task scheduler.

        Args:
            check_interval: How often to check for due jobs (seconds).
            store: Optional :class:`~quadkit.tasks.scheduling.persistence.SchedulerStore`
                for durable persistence of job definitions and next-run times.
                When provided, all schedule/unschedule operations are persisted
                and the scheduler can be restored after restart via
                :meth:`restore_from_store`.
        """
        if (
            type(check_interval) not in (int, float)
            or not 0 < check_interval <= 2_147_483_647
        ):
            raise ValueError("check_interval must be a positive finite number")
        self.scheduled_jobs: dict[str, ScheduledJob] = {}
        self.running = False
        self.check_interval = check_interval
        self._dependency_resolver: DependencyResolver = DependencyResolver()
        self._store: SchedulerStore | None = store
        self._check_lock = asyncio.Lock()
        self._mutation_lock = asyncio.Lock()
        self._mutation_owner: asyncio.Task[object] | None = None
        self._stop_event = asyncio.Event()
        self._loop_active = False

    def schedule_job_sync(
        self,
        job_template: JobTemplateProtocol | JobProtocol,
        cron_expression: str,
        job_id: str | None = None,
    ) -> str:
        """Schedule a job with cron expression (sync, no persistence).

        For the primary async version with store persistence, use
        :meth:`schedule_job`.

        Args:
            job_template: JobProtocol template or JobProtocol to schedule
            cron_expression: Cron expression (e.g., "0 9 * * 1-5")
            job_id: Optional job ID, generated if not provided

        Returns:
            JobProtocol ID for the scheduled job
        """
        self._reject_sync_during_mutation()
        job_id, job, resolver = self._prepare_job(job_template, cron_expression, job_id)
        self.scheduled_jobs[job_id] = job
        self._dependency_resolver = resolver
        self._log("info", "scheduler.job_scheduled")
        return job_id

    @staticmethod
    def _log(level: str, message: str, **fields: object) -> None:
        # Logging cannot turn an already applied change into an apparent failure.
        try:
            getattr(logger, level)(message, **fields)
        except Exception:  # noqa: BLE001, S110 — logging is observational only
            pass

    def _reject_sync_during_mutation(self) -> None:
        if self._mutation_owner is not None:
            raise RuntimeError("Scheduler persistence operation is in progress")

    @asynccontextmanager
    async def _mutation(self) -> AsyncIterator[None]:
        current = asyncio.current_task()
        if current is not None and current is self._mutation_owner:
            raise RuntimeError("Reentrant scheduler persistence operation")
        async with self._mutation_lock:
            self._mutation_owner = current
            try:
                yield
            finally:
                self._mutation_owner = None

    def _prepare_job(
        self,
        job_template: JobTemplateProtocol | JobProtocol,
        cron_expression: str,
        job_id: str | None,
    ) -> tuple[str, ScheduledJob, DependencyResolver]:
        if isinstance(job_template, JobProtocol):
            template = JobTemplateProtocol.from_job(job_template)
        else:
            if not isinstance(job_template.depends_on, list):
                raise TypeError("Dependencies must be a list of nonempty job IDs")
            template = replace(job_template, depends_on=job_template.depends_on.copy())
        validate_template(template)
        if job_id is None:
            job_id = f"scheduled_{uuid.uuid4().hex}"
        if type(cron_expression) is not str or not cron_expression.strip():
            raise ValueError("Invalid scheduled cron expression")
        cron = CronExpression(cron_expression)
        job = ScheduledJob(template, cron_expression, cron.get_next(), enabled=True)
        validate_schedule(job)
        resolver = self._dependency_resolver.copy()
        resolver.register(job_id, template.depends_on)
        return job_id, job, resolver

    async def schedule_job(
        self,
        job_template: JobTemplateProtocol | JobProtocol,
        cron_expression: str,
        job_id: str | None = None,
    ) -> str:
        """Schedule a job and persist to store if one is configured.

        This is the primary async method.  For a synchronous variant
        without persistence, use :meth:`schedule_job_sync`.

        Args:
            job_template: JobProtocol template or JobProtocol to schedule.
            cron_expression: Cron expression (e.g., ``"0 9 * * 1-5"``).
            job_id: Optional job ID, generated if not provided.

        Returns:
            JobProtocol ID for the scheduled job.
        """
        async with self._mutation():
            job_id, job, resolver = self._prepare_job(
                job_template, cron_expression, job_id
            )
            # Snapshot both publication and store inputs before yielding. Custom
            # deepcopy hooks may still deliberately retain shared references.
            job = deepcopy(job)
            validate_schedule(job)
            resolver.register(job_id, job.job_template.depends_on)
            if self._store is not None:
                await self._store.save_job(job_id, deepcopy(job))
            self.scheduled_jobs[job_id] = job
            self._dependency_resolver = resolver
        self._log("info", "scheduler.job_scheduled")
        return job_id

    async def restore_from_store(self) -> int:
        """Restore all persisted job definitions from the configured store.

        Merges persisted jobs into :attr:`scheduled_jobs`, replacing matching
        IDs. The combined dependency graph is validated before local state is
        changed. Serialized with other persistence operations on this instance;
        it does not coordinate other schedulers or in-flight enqueues.

        Returns:
            Number of jobs restored.

        Raises:
            RuntimeError: If no :class:`~quadkit.tasks.scheduling.persistence.SchedulerStore`
                was provided at construction.
        """
        if self._store is None:
            msg = "Cannot restore: no SchedulerStore configured"
            raise RuntimeError(msg)
        async with self._mutation():
            persisted = deepcopy(await self._store.load_jobs())
            if type(persisted) is not dict:
                raise ValueError("Invalid persisted schedule")
            combined = {**self.scheduled_jobs, **persisted}
            resolver = DependencyResolver()
            for job_id, job in combined.items():
                validate_schedule(job)
                resolver.register(job_id, job.job_template.depends_on)
            self.scheduled_jobs.update(persisted)
            self._dependency_resolver = resolver
        self._log("info", "scheduler.restored", count=len(persisted))
        return len(persisted)

    def unschedule_job_sync(self, job_id: str) -> bool:
        """Remove a scheduled job (sync, no store deletion).

        For the primary async version with store deletion, use
        :meth:`unschedule_job`.

        Args:
            job_id: JobProtocol ID to remove

        Returns:
            True if job was removed, False if not found
        """
        self._reject_sync_during_mutation()
        if job_id in self.scheduled_jobs:
            del self.scheduled_jobs[job_id]
            self._dependency_resolver.remove(job_id)
            self._log("info", "scheduler.job_unscheduled")
            return True
        return False

    async def unschedule_job(self, job_id: str) -> bool:
        """Remove a scheduled job and delete it from the store.

        This is the primary async method.  For a synchronous variant
        without store deletion, use :meth:`unschedule_job_sync`.

        Args:
            job_id: JobProtocol ID to remove.

        Returns:
            True if job was removed, False if not found.
        """
        async with self._mutation():
            if job_id not in self.scheduled_jobs:
                return False
            if self._store is not None:
                await self._store.delete_job(job_id)
            del self.scheduled_jobs[job_id]
            self._dependency_resolver.remove(job_id)
        self._log("info", "scheduler.job_unscheduled")
        return True

    def get_scheduled_jobs(self) -> list[ScheduledJob]:
        """Get all scheduled jobs

        Returns:
            List of all scheduled jobs
        """
        return list(self.scheduled_jobs.values())

    def get_scheduled_job(self, job_id: str) -> ScheduledJob | None:
        """Get a specific scheduled job

        Args:
            job_id: JobProtocol ID

        Returns:
            ScheduledJob or None if not found
        """
        return self.scheduled_jobs.get(job_id)

    async def start_scheduler(
        self,
        enqueue_callback: Callable[
            [JobProtocol], Awaitable[Result[str, TaskQueueError]]
        ],
    ) -> None:
        """Start the scheduler loop.

        Args:
            enqueue_callback: Queue enqueue method returning ``Ok(nonempty ID)``
                on acceptance or ``Err`` on rejection.
        """
        if self._loop_active:
            raise RuntimeError("Scheduler loop already active")
        self._loop_active = True
        self.running = True
        self._stop_event = asyncio.Event()
        self._log("info", "Task scheduler started")
        try:
            while self.running:
                try:
                    await self._check_scheduled_jobs(enqueue_callback)
                except Exception as exc:  # noqa: BLE001 — resilience boundary
                    self._log(
                        "error",
                        "scheduler_loop_failed",
                        error_type=safe_error_type(exc),
                    )
                if not self.running:
                    break
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self.check_interval
                    )
                except TimeoutError:
                    pass
        finally:
            self.running = False
            self._loop_active = False
            self._stop_event.set()

    async def stop_scheduler(self) -> None:
        """Request stop and wake an idle loop; in-flight work is not cancelled."""
        self.running = False
        self._stop_event.set()
        self._log("info", "Task scheduler stopped")

    async def _check_scheduled_jobs(
        self,
        enqueue_callback: Callable[
            [JobProtocol], Awaitable[Result[str, TaskQueueError]]
        ],
    ) -> None:
        """Enqueue due jobs after receiving an explicit queue acknowledgement.

        Concurrent checks on this scheduler instance are serialized; this does
        not coordinate separate processes or make queue and store writes atomic.
        """
        async with self._check_lock:
            current_time = time.time()
            for job_id, scheduled_job in list(self.scheduled_jobs.items()):
                try:
                    # Wait for any in-flight persistence change before choosing
                    # an occurrence. Release before invoking the queue callback.
                    async with self._mutation():
                        if self.scheduled_jobs.get(job_id) is not scheduled_job:
                            continue
                        if (
                            not scheduled_job.enabled
                            or current_time < scheduled_job.next_run
                        ):
                            continue
                        job = scheduled_job.job_template.create_job()
                    result = await enqueue_callback(job)
                    if isinstance(result, Err):
                        self._log("warning", "scheduler_job_rejected")
                        continue
                    if not isinstance(result, Ok):
                        raise TypeError("Queue did not acknowledge the scheduled job")
                    accepted_id = result.unwrap()
                    if not isinstance(accepted_id, str) or not accepted_id.strip():
                        raise ValueError("Queue returned an invalid job ID")
                    self._log("info", "scheduler.job_enqueued")

                    # Serialize the identity check and next-run write against
                    # schedule, unschedule and restore. Never hold this lock
                    # across the callback, which may change schedules itself.
                    async with self._mutation():
                        if self.scheduled_jobs.get(job_id) is not scheduled_job:
                            continue
                        scheduled_job.next_run = scheduled_job.calculate_next_run()
                        if self._store is not None:
                            try:
                                await self._store.update_next_run(
                                    job_id, scheduled_job.next_run
                                )
                            except Exception as exc:  # noqa: BLE001 — best-effort
                                self._log(
                                    "error",
                                    "scheduler_next_run_persist_failed",
                                    error_type=safe_error_type(exc),
                                )

                except Exception as exc:  # noqa: BLE001 — handler isolation
                    # One malformed template or queue failure must not starve other jobs.
                    self._log(
                        "error",
                        "scheduler_job_enqueue_failed",
                        error_type=safe_error_type(exc),
                    )

    async def set_job_enabled(self, job_id: str, enabled: bool) -> bool:
        """Persist and publish a schedule's enabled state, returning False if absent.

        This serializes with other mutations on this scheduler instance. It does
        not recall a previously selected occurrence or fence other schedulers.
        A store error or cancellation can follow a committed write.
        """
        if type(job_id) is not str or not job_id.strip():
            raise ValueError("Scheduled job ID must be a nonempty string")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        async with self._mutation():
            current = self.scheduled_jobs.get(job_id)
            if current is None:
                return False
            proposal = deepcopy(current)
            proposal.enabled = enabled
            validate_schedule(proposal)
            if self._store is not None:
                write: Awaitable[object] = self._store.save_job(
                    job_id, deepcopy(proposal)
                )
                result = await write
                if result is not None:
                    raise RuntimeError(
                        "Invalid scheduler store acknowledgement; outcome unknown"
                    )
            # Preserve object identity: an already-selected accepted occurrence
            # must still advance its next run, even when disabled during enqueue.
            current.enabled = enabled
        self._log(
            "info", "scheduler.job_enabled" if enabled else "scheduler.job_disabled"
        )
        return True

    def enable_job(self, job_id: str) -> bool:
        """Enable a scheduled job locally without persisting it.

        Args:
            job_id: JobProtocol ID

        Returns:
            True if job was enabled
        """
        self._reject_sync_during_mutation()
        job = self.scheduled_jobs.get(job_id)
        if job:
            job.enabled = True
            self._log("info", "scheduler.job_enabled")
            return True
        return False

    def disable_job(self, job_id: str) -> bool:
        """Disable a scheduled job locally without persisting it.

        Args:
            job_id: JobProtocol ID

        Returns:
            True if job was disabled
        """
        self._reject_sync_during_mutation()
        job = self.scheduled_jobs.get(job_id)
        if job:
            job.enabled = False
            self._log("info", "scheduler.job_disabled")
            return True
        return False

    def get_next_run_times(self) -> dict[str, float]:
        """Get next run times for all enabled scheduled jobs

        Returns:
            Dictionary mapping job ID to next run timestamp
        """
        return {
            job_id: scheduled_job.next_run
            for job_id, scheduled_job in self.scheduled_jobs.items()
            if scheduled_job.enabled
        }
