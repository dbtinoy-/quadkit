"""Simple, sequential saga coordination manager.

``SagaManagerProtocol`` is the **recommended starting point** for implementing the SagaProtocol
pattern in most applications.  It executes a saga's steps one at a time in the
order they are defined, automatically retrying transient failures and running
compensating transactions in reverse order if any step fails.

Usage guide
-----------
* Register saga classes (subclasses of :class:`~quadkit.events.sagas.base.SagaBase`)
  via :meth:`SagaManagerProtocol.register`.
* Start a saga with :meth:`SagaManagerProtocol.start`; execution runs in a managed
  background ``asyncio.Task``.
* Poll the current state through :meth:`SagaManagerProtocol.get`.

Relationship to ``SagaOrchestrator``
--------------------------------------
``SagaManagerProtocol`` handles the common case: **sequential steps, single compensation
chain, automatic retries**.  When the business process requires *parallel*
step execution, *conditional transitions* between steps, or *state-machine-style*
flow control, use
:class:`~quadkit.events.sagas.orchestrator.SagaOrchestrator` instead.

Decision table:

+--------------------------------------------+--------------------+----------------------+
| Need                                       | Use                | Module               |
+============================================+====================+======================+
| Sequential steps, simple compensation     | ``SagaManagerProtocol``    | ``sagas.manager``    |
+--------------------------------------------+--------------------+----------------------+
| Parallel steps, conditional transitions   | ``SagaOrchestrator`` | ``sagas.orchestrator`` |
+--------------------------------------------+--------------------+----------------------+

Start with ``SagaManagerProtocol`` and migrate to ``SagaOrchestrator`` only when the
orchestration requirements outgrow the sequential model.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
import inspect
import math
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from quadkit.concurrency.task_utils import create_tracked_task
from quadkit.contracts.workflow.steps import SagaStep
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas._lifecycle import SagaLifecycle
from quadkit.events.sagas.context import (
    SagaContext,
    SagaStepResult,
    _snapshot_recovery_context,
)
from quadkit.events.sagas.store import (
    InMemorySagaStore,
    SagaStore,
    _admission_fingerprint,
    _check_recovery_provenance,
    _checkpoint_unstarted_recovery,
    _claim_for_execution,
    _interrupted_snapshot_key,
    _pristine_pending,
    _raise_if_cancel_requested,
    _SagaCheckpoint,
    _unstarted_recovery_snapshot,
    _valid_version,
)
from quadkit.events.sagas.types import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
)
from quadkit.logging import get_logger, safe_error_type
from quadkit.serialization.strict_json import snapshot_json

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from quadkit.events.sagas.base import SagaBase

logger = get_logger(__name__)


class SagaManagerProtocol:
    """Orchestrates saga execution, retries, and compensation."""

    def __init__(self, store: SagaStore | None = None) -> None:
        self._store: SagaStore = store if store is not None else InMemorySagaStore()
        self._factories: dict[str, type[SagaBase]] = {}
        self._versions: dict[str, str | None] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._lifecycle = SagaLifecycle(self._background_tasks)
        self._active_ids: set[str] = set()

    def register(
        self, saga_class: type[SagaBase], *, version: str | None = None
    ) -> None:
        """Register a saga class with an optional operator-managed version label."""
        if not _valid_version(version):
            raise ValueError("Invalid saga definition version")
        name = saga_class.name
        if not name:
            raise ValueError(f"{saga_class.__name__}.name must be set")
        self._factories[name] = saga_class
        self._versions[name] = version
        logger.debug("Registered saga: %s", name)

    async def close(self, *, cancel: bool = False) -> None:
        """Permanently stop admission and wait for local work to finish.

        ``cancel=True`` requests cancellation of owned background tasks; it does
        not cancel caller-owned admission or manual-recovery operations.
        """
        await self._lifecycle.close(cancel=cancel)

    async def start(
        self,
        saga_name: str,
        data: dict[str, Any] | None = None,
        saga_id: str | None = None,
    ) -> str:
        """Start a new saga execution unless shutdown has begun."""
        token = self._lifecycle.begin()
        try:
            return await self._start(saga_name, data, saga_id)
        finally:
            self._lifecycle.finish(token)

    async def _start(
        self, saga_name: str, data: dict[str, Any] | None, saga_id: str | None
    ) -> str:
        if saga_name not in self._factories:
            raise KeyError(f"No saga registered with name '{saga_name}'")

        if saga_id is None:
            saga_id = str(uuid4())
        if type(saga_id) is not str or not saga_id.strip() or len(saga_id) > 255:
            raise ValueError(
                "saga_id must be a nonempty string of at most 255 characters"
            )
        if data is not None and type(data) is not dict:
            raise ValueError("saga data must be a plain JSON object or None")
        try:
            snapshot = snapshot_json(data) if data is not None else {}
        except (TypeError, ValueError, RecursionError):
            raise ValueError("saga data must be a plain JSON object") from None
        saga_class = self._factories[saga_name]
        record = SagaRecord(
            saga_id=saga_id,
            saga_name=saga_name,
            status=SagaStatus.PENDING,
            data=snapshot,
            runner_kind="sequential",
            definition_version=self._versions[saga_name],
        )
        fingerprint = _admission_fingerprint(record)
        if saga_id in self._active_ids:
            raise EventStoreError("Saga ID already exists or is active")
        self._active_ids.add(saga_id)
        launched = False
        try:
            _raise_if_cancel_requested()
            created = await self._store.create(record)
            _raise_if_cancel_requested()
            if type(created) is not bool:
                raise EventStoreError("Invalid saga creation acknowledgement")
            if not created:
                raise EventStoreError("Saga ID already exists")

            coro = self._run(saga_id, saga_class, fingerprint)
            try:
                task = create_tracked_task(
                    coro, self._background_tasks, name=f"saga_{saga_id}"
                )
            except BaseException:  # noqa: BLE001 — closes a coroutine that was created but never awaited
                if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                    coro.close()
                raise
            task.add_done_callback(lambda _: self._active_ids.discard(saga_id))
            self._lifecycle.track(task)
            launched = True
            return saga_id
        finally:
            if not launched:
                self._active_ids.discard(saga_id)

    async def recover_pending(
        self, saga_id: str, *, confirm_fenced: bool, confirm_compatible: bool
    ) -> None:
        """Execute a pristine pending saga after operator-verified external fencing.

        This is an awaited manual recovery, not a distributed claim. Confirm
        the provenance and compatible definition, reconcile effects, and fence
        every other writer before calling. Running or compensating records are
        refused; side effects remain nontransactional.
        """
        token = self._lifecycle.begin()
        try:
            await self._recover_pending(saga_id, confirm_fenced, confirm_compatible)
        finally:
            self._lifecycle.finish(token)

    async def _recover_pending(
        self, saga_id: str, confirm_fenced: bool, confirm_compatible: bool
    ) -> None:
        if type(saga_id) is not str or not saga_id.strip() or len(saga_id) > 255:
            raise ValueError(
                "saga_id must be a nonempty string of at most 255 characters"
            )
        if confirm_fenced is not True:
            raise ValueError("External fencing must be explicitly confirmed")
        if confirm_compatible is not True:
            raise ValueError(
                "Saga provenance and compatible definition must be confirmed"
            )
        if saga_id in self._active_ids:
            raise EventStoreError("Saga ID already exists or is active")
        self._active_ids.add(saga_id)
        try:
            try:
                record = deepcopy(await self._store.load(saga_id))
            except Exception:  # noqa: BLE001 — store and copy errors may contain private data
                raise EventStoreError("Could not load saga for recovery") from None
            if not _pristine_pending(record) or record.saga_id != saga_id:
                raise EventStoreError("Saga is missing or not pristine pending")
            saga_class = self._factories.get(record.saga_name)
            if saga_class is None:
                raise EventStoreError("Saga factory not registered")
            _check_recovery_provenance(
                record, "sequential", self._versions[record.saga_name]
            )
            checkpoint = await _claim_for_execution(self._store, record)
            await self._run_record(record, saga_class, checkpoint)
        finally:
            self._active_ids.discard(saga_id)

    async def recover_unstarted(
        self,
        expected: SagaRecord,
        *,
        confirm_fenced: bool,
        confirm_compatible: bool,
        confirm_reconciled: bool,
    ) -> None:
        """Run an observed RUNNING/no-step record after operator reconciliation.

        The caller must fence all other workers and writers throughout execution,
        verify definition and data compatibility, and reconcile possible effects
        including setup effects. A conditional checkpoint is not a lease.
        """
        token = self._lifecycle.begin()
        try:
            if (
                confirm_fenced is not True
                or confirm_compatible is not True
                or confirm_reconciled is not True
            ):
                raise ValueError(
                    "External fencing, compatibility and reconciliation must be confirmed"
                )
            record = _unstarted_recovery_snapshot(expected)
            if record.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(record.saga_id)
            try:
                saga_class = self._factories.get(record.saga_name)
                if saga_class is None:
                    raise EventStoreError("Saga factory not registered")
                _check_recovery_provenance(
                    record, "sequential", self._versions[record.saga_name]
                )
                checkpoint = await _checkpoint_unstarted_recovery(self._store, record)
                await self._run_record(record, saga_class, checkpoint)
            finally:
                self._active_ids.discard(record.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def recover_completed_prefix(
        self,
        expected: SagaRecord,
        *,
        confirm_fenced: bool,
        confirm_compatible: bool,
        confirm_reconciled: bool,
        confirm_context: bool,
        reconstructed_context: SagaContext | None = None,
    ) -> None:
        """Resume a sequential completed-prefix boundary after operator review.

        All writers must remain externally fenced; the caller must reconcile all
        effects and attest that the reconstructed context is semantically safe.
        An optional context is strict-JSON detached, replaces the default context,
        and is not itself persisted. This does not resume an in-flight step or
        compensation and is not a lease.
        """
        token = self._lifecycle.begin()
        try:
            if (
                confirm_fenced is not True
                or confirm_compatible is not True
                or confirm_reconciled is not True
                or confirm_context is not True
            ):
                raise ValueError(
                    "Fencing, compatibility, reconciliation and context must be confirmed"
                )
            try:
                record = deepcopy(expected)
                _interrupted_snapshot_key(record)
                if (
                    record.status is not SagaStatus.RUNNING
                    or record.error is not None
                    or not record.steps
                    or any(
                        state.status is not SagaStepStatus.COMPLETED
                        or state.error is not None
                        or state.attempts < 1
                        or state.started_at is None
                        or state.completed_at is None
                        or state.compensation_reconciliation_id is not None
                        for state in record.steps.values()
                    )
                ):
                    raise ValueError("Not a completed-prefix boundary")
            except Exception:  # noqa: BLE001 — snapshot and copy errors may be sensitive
                raise EventStoreError(
                    "Invalid completed-prefix saga snapshot"
                ) from None
            context = _snapshot_recovery_context(record, reconstructed_context)
            if record.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(record.saga_id)
            try:
                saga_class = self._factories.get(record.saga_name)
                if saga_class is None:
                    raise EventStoreError("Saga factory not registered")
                _check_recovery_provenance(
                    record, "sequential", self._versions[record.saga_name]
                )
                checkpoint = _SagaCheckpoint(self._store, record)
                await checkpoint.save(record)
                await self._run_record(
                    record,
                    saga_class,
                    checkpoint,
                    resume_completed=True,
                    recovery_context=context,
                )
            finally:
                self._active_ids.discard(record.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def recover_compensation_boundary(
        self,
        expected: SagaRecord,
        *,
        confirm_fenced: bool,
        confirm_compatible: bool,
        confirm_reconciled: bool,
        confirm_context: bool,
        reconstructed_context: SagaContext | None = None,
    ) -> None:
        """Resume recorded-pending compensations at an observed boundary.

        The operator must fence all writers and reconcile every action and
        compensation effect, including setup, and attest context sufficiency.
        Pending status is not proof a compensation did not run. Recorded
        in-flight compensations are refused; checkpoints are not leases.
        """
        token = self._lifecycle.begin()
        try:
            if (
                confirm_fenced is not True
                or confirm_compatible is not True
                or confirm_reconciled is not True
                or confirm_context is not True
            ):
                raise ValueError(
                    "Fencing, compatibility, reconciliation and context must be confirmed"
                )
            try:
                record = deepcopy(expected)
                _interrupted_snapshot_key(record)
                if record.status is not SagaStatus.COMPENSATING or not record.steps:
                    raise ValueError("Not a compensation boundary")
                states = list(record.steps.values())
                failed = states[-1]
                if (
                    failed.status is not SagaStepStatus.FAILED
                    or failed.error != record.error
                    or failed.output
                    or failed.reconciliation_id is not None
                    or failed.compensation_reconciliation_id is not None
                    or any(
                        state.attempts < 1
                        or state.started_at is None
                        or state.completed_at is None
                        for state in states
                    )
                ):
                    raise ValueError("Invalid failed action")
                seen_finished = False
                for state in states[:-1]:
                    if state.status is SagaStepStatus.COMPLETED:
                        if (
                            seen_finished
                            or state.error is not None
                            or state.compensation_reconciliation_id is not None
                        ):
                            raise ValueError("Invalid pending compensation")
                    elif state.status is SagaStepStatus.COMPENSATED:
                        if state.error is not None:
                            raise ValueError("Invalid completed compensation")
                        seen_finished = True
                    elif state.status is SagaStepStatus.FAILED:
                        if state.error != "Saga compensation failed":
                            raise ValueError("Invalid failed compensation")
                        seen_finished = True
                    else:
                        raise ValueError("In-flight or invalid compensation")
            except Exception:  # noqa: BLE001 — snapshot and copy errors may be sensitive
                raise EventStoreError(
                    "Invalid compensation boundary snapshot"
                ) from None
            context = _snapshot_recovery_context(record, reconstructed_context)
            if record.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(record.saga_id)
            try:
                saga_class = self._factories.get(record.saga_name)
                if saga_class is None:
                    raise EventStoreError("Saga factory not registered")
                _check_recovery_provenance(
                    record, "sequential", self._versions[record.saga_name]
                )
                checkpoint = _SagaCheckpoint(self._store, record)
                await checkpoint.save(record)
                await self._run_record(
                    record,
                    saga_class,
                    checkpoint,
                    resume_compensation=True,
                    recovery_context=context,
                )
            finally:
                self._active_ids.discard(record.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def get(self, saga_id: str) -> SagaRecord | None:
        """Get the current state of a saga."""
        return await self._store.load(saga_id)

    async def _run(
        self,
        saga_id: str,
        saga_class: type[SagaBase] | None = None,
        admitted: tuple[str, str, str, datetime, str | None, str | None] | None = None,
    ) -> None:
        """Internal: execute all saga steps in order."""
        try:
            record = deepcopy(await self._store.load(saga_id))
        except Exception:  # noqa: BLE001 — store and copy errors may contain private data
            raise EventStoreError("Could not load saga for execution") from None
        if record is None:
            logger.error("SagaProtocol %s not found", saga_id)
            return
        if not isinstance(record, SagaRecord) or record.saga_id != saga_id:
            raise EventStoreError("Invalid saga identity")

        if not _pristine_pending(record):
            raise EventStoreError("Saga is missing or not pristine pending")
        if admitted is not None and _admission_fingerprint(record) != admitted:
            raise EventStoreError("Loaded saga does not match admission")
        checkpoint = await _claim_for_execution(self._store, record)
        await self._run_record(record, saga_class, checkpoint)

    async def _run_record(
        self,
        record: SagaRecord,
        saga_class: type[SagaBase] | None,
        checkpoint: _SagaCheckpoint,
        *,
        resume_completed: bool = False,
        resume_compensation: bool = False,
        recovery_context: SagaContext | None = None,
    ) -> None:
        saga_id = record.saga_id

        # Validate the entire plan before any action or compensation can run.
        try:
            if saga_class is None:
                saga_class = self._factories.get(record.saga_name)
            if saga_class is None:
                raise ValueError("Saga factory not registered")
            saga = saga_class()
            steps = tuple(saga._get_steps())
            names: set[str] = set()
            for step in steps:
                if not isinstance(step, SagaStep):
                    raise TypeError("Invalid saga step")
                if (
                    type(step.name) is not str
                    or not step.name.strip()
                    or step.name in names
                ):
                    raise ValueError("Invalid or duplicate saga step name")
                names.add(step.name)
                if not callable(step.action) or (
                    step.compensation is not None and not callable(step.compensation)
                ):
                    raise ValueError("Invalid saga callable")
                if type(step.max_retries) is not int or step.max_retries < 0:
                    raise ValueError("Invalid saga retry count")
                if (
                    type(step.retry_delay) not in (int, float)
                    or not math.isfinite(step.retry_delay)
                    or step.retry_delay < 0
                ):
                    raise ValueError("Invalid saga retry delay")
            ctx = (
                recovery_context
                if recovery_context is not None
                else SagaContext(
                    saga_id=saga_id,
                    saga_name=record.saga_name,
                    data=dict(record.data),
                )
            )
        except Exception as exc:  # noqa: BLE001 — untrusted saga setup boundary
            logger.warning("saga_setup_failed", error_type=safe_error_type(exc))
            if resume_completed or resume_compensation:
                raise EventStoreError("Could not prepare saga recovery plan") from None
            record.status = SagaStatus.FAILED
            record.error = "Saga setup failed"
            record.completed_at = datetime.now(UTC)
            await checkpoint.save(record)
            return

        if resume_compensation:
            count = len(record.steps)
            if count > len(steps) or list(record.steps) != [
                step.name for step in steps[:count]
            ]:
                raise EventStoreError("Saga snapshot is not a compensation plan prefix")
            previous = steps[: count - 1]
            if recovery_context is None:
                ctx.step_results.update(
                    (step.name, record.steps[step.name].output) for step in previous
                )
            pending = [
                step
                for step in previous
                if record.steps[step.name].status is SagaStepStatus.COMPLETED
            ]
            await self._compensate(
                pending,
                ctx,
                record,
                checkpoint,
                all_compensated=all(
                    record.steps[step.name].status is not SagaStepStatus.FAILED
                    for step in previous
                ),
            )
            return

        completed_steps: list[SagaStep] = []
        if resume_completed:
            count = len(record.steps)
            if count > len(steps) or set(record.steps) != {
                step.name for step in steps[:count]
            }:
                raise EventStoreError("Saga snapshot is not a completed plan prefix")
            completed_steps.extend(steps[:count])
            if recovery_context is None:
                ctx.step_results.update(
                    (step.name, record.steps[step.name].output)
                    for step in completed_steps
                )

        async def save_attempt() -> None:
            await checkpoint.save(record)

        for step in steps[len(completed_steps) :]:
            step_record = SagaStepRecord(step_name=step.name)
            record.steps[step.name] = step_record

            result = await self._execute_step(step, ctx, step_record, save_attempt)

            if result.success:
                step_record.status = SagaStepStatus.COMPLETED
                step_record.output = result.output
                ctx.step_results[step.name] = result.output
                completed_steps.append(step)
                await checkpoint.save(record)
            else:
                step_record.status = SagaStepStatus.FAILED
                step_record.error = result.error
                record.error = result.error
                await checkpoint.save(record)

                # Compensate all completed steps in reverse
                await self._compensate(completed_steps, ctx, record, checkpoint)
                return

        record.status = SagaStatus.COMPLETED
        record.completed_at = datetime.now(UTC)
        await checkpoint.save(record)
        logger.info("SagaProtocol %s completed successfully", saga_id)

    async def _execute_step(
        self,
        step: SagaStep,
        ctx: SagaContext,
        step_record: SagaStepRecord,
        before_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> SagaStepResult:
        """Execute a single step with retries."""
        step_record.status = SagaStepStatus.RUNNING
        step_record.started_at = datetime.now(UTC)

        last_error = "Saga step failed"
        for attempt in range(step.max_retries + 1):
            _raise_if_cancel_requested()
            step_record.attempts = attempt + 1
            if before_attempt is not None:
                await before_attempt()
            _raise_if_cancel_requested()
            try:
                result: Any = await step.action(ctx)
                _raise_if_cancel_requested()
            except Exception as exc:  # noqa: BLE001 — isolate user step exceptions
                _raise_if_cancel_requested()
                last_error = f"Saga step failed ({safe_error_type(exc)})"
                logger.warning(
                    "saga_step_failed",
                    attempt=attempt + 1,
                    error_type=safe_error_type(exc),
                )
                if attempt < step.max_retries:
                    await asyncio.sleep(step.retry_delay)
                continue
            step_record.completed_at = datetime.now(UTC)
            if (
                not isinstance(result, SagaStepResult)
                or type(result.success) is not bool
                or not isinstance(result.output, dict)
                or (result.error is not None and not isinstance(result.error, str))
            ):
                return SagaStepResult.fail("Invalid saga step result")
            return result

        step_record.completed_at = datetime.now(UTC)
        return SagaStepResult.fail(last_error)

    async def _compensate(
        self,
        completed_steps: list[SagaStep],
        ctx: SagaContext,
        record: SagaRecord,
        checkpoint: _SagaCheckpoint,
        *,
        all_compensated: bool = True,
    ) -> None:
        """Run compensation for completed steps in reverse order."""
        record.status = SagaStatus.COMPENSATING
        await checkpoint.save(record)

        for step in reversed(completed_steps):
            _raise_if_cancel_requested()
            step_record = record.steps.get(step.name)
            if step_record:
                step_record.status = SagaStepStatus.COMPENSATING
            await checkpoint.save(record)

            try:
                if step.compensation is None:
                    success = False
                else:
                    result: Any = await cast("Any", step.compensation)(ctx)
                    _raise_if_cancel_requested()
                    success = (
                        isinstance(result, SagaStepResult)
                        and type(result.success) is bool
                        and result.success
                        and isinstance(result.output, dict)
                        and (result.error is None or isinstance(result.error, str))
                    )
            except Exception as exc:  # noqa: BLE001 — attempt remaining compensations
                logger.error(
                    "saga_compensation_failed", error_type=safe_error_type(exc)
                )
                success = False

            if not success:
                all_compensated = False
            if step_record:
                step_record.status = (
                    SagaStepStatus.COMPENSATED if success else SagaStepStatus.FAILED
                )
                if not success:
                    step_record.error = "Saga compensation failed"
            await checkpoint.save(record)

        record.status = SagaStatus.COMPENSATED if all_compensated else SagaStatus.FAILED
        await checkpoint.save(record)
        logger.info("saga_compensation_finished", compensated=all_compensated)
