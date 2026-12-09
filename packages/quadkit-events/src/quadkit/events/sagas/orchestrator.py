"""Advanced saga orchestration with parallel steps and state machine transitions.

``SagaOrchestrator`` handles **complex, non-sequential saga flows** where steps
can run in *parallel*, transitions between steps are *conditional*, and failure
routing requires *explicit on-failure targets*.  It is the right tool when the
simpler :class:`~quadkit.events.sagas.manager.SagaManagerProtocol` (sequential,
single-chain) is insufficient.

Key capabilities
----------------
* **Parallel execution** — define sibling steps inside
  :attr:`OrchestratedStep.parallel`; they are executed concurrently via
  ``asyncio.gather`` and their results are merged before advancing.
* **Conditional transitions** — each :class:`OrchestratedStep` carries a
  ``next_step`` (success path) and an ``on_failure`` (failure path), forming a
  directed graph rather than a linear list.
* **Graph-based compensation** — successful leaf actions are compensated in
  reverse observed completion order across the executed sub-graph.

Relationship to ``SagaManagerProtocol``
---------------------------------
:class:`~quadkit.events.sagas.manager.SagaManagerProtocol` is the **recommended
starting point** for most saga implementations.  It is simpler to configure and
covers the majority of use cases (sequential steps with automatic retries and
compensation).  Migrate to ``SagaOrchestrator`` only when the orchestration
requirements are explicitly non-sequential or require parallel compensation
branches.

Quick comparison:

+--------------------------------------------+--------------------+----------------------+
| Need                                       | Use                | Module               |
+============================================+====================+======================+
| Sequential steps, simple compensation     | ``SagaManagerProtocol``    | ``sagas.manager``    |
+--------------------------------------------+--------------------+----------------------+
| Parallel steps, conditional transitions   | ``SagaOrchestrator`` | ``sagas.orchestrator`` |
+--------------------------------------------+--------------------+----------------------+
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import inspect
from typing import Any, Protocol, cast, runtime_checkable
from uuid import uuid4

from quadkit.concurrency.task_utils import create_tracked_task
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
    _checkpoint_pair,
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
from quadkit.serialization.strict_json import snapshot_json


@runtime_checkable
class SagaAction(Protocol):
    """Protocol for a saga action/step."""

    async def execute(self, ctx: SagaContext) -> SagaStepResult:
        """Execute the action."""
        ...

    async def compensate(self, ctx: SagaContext) -> SagaStepResult:
        """Compensate the action if it fails or saga aborts."""
        ...


@dataclass
class OrchestratedStep:
    """A step within an orchestrated saga."""

    name: str
    action: SagaAction
    next_step: str | None = None
    on_failure: str | None = None  # Transition to another step on failure
    parallel: list[OrchestratedStep] = field(default_factory=list)


@dataclass(frozen=True)
class _PlanStep:
    """Immutable structure; action objects deliberately remain caller-owned."""

    name: str
    action: SagaAction
    next_step: str | None
    on_failure: str | None
    parallel: tuple[_PlanStep, ...]


def _make_plan(saga_name: str, steps: list[OrchestratedStep]) -> dict[str, _PlanStep]:
    if type(saga_name) is not str or not saga_name.strip() or len(saga_name) > 255:
        raise ValueError(
            "Saga name must be a nonempty string of at most 255 characters"
        )
    if not isinstance(steps, list) or not steps:
        raise ValueError("Saga requires a nonempty list of steps")

    names: set[str] = set()

    def clone(step: OrchestratedStep, depth: int, *, nested: bool) -> _PlanStep:
        if depth > 64:
            raise ValueError("Parallel saga nesting exceeds 64 levels")
        if not isinstance(step, OrchestratedStep):
            raise TypeError("Invalid orchestrated step")
        if type(step.name) is not str or not step.name.strip() or step.name in names:
            raise ValueError("Invalid or duplicate orchestrated step name")
        names.add(step.name)
        if not isinstance(step.parallel, list):
            raise TypeError("Parallel steps must be a list")
        for target in (step.next_step, step.on_failure):
            if target is not None and (type(target) is not str or not target.strip()):
                raise ValueError("Invalid saga transition")
            if nested and target is not None:
                raise ValueError("Parallel children cannot declare transitions")
        if not step.parallel and (
            not callable(getattr(step.action, "execute", None))
            or not callable(getattr(step.action, "compensate", None))
        ):
            raise ValueError("Saga leaf requires execute and compensate callables")
        children = tuple(
            clone(child, depth + 1, nested=True) for child in step.parallel
        )
        return _PlanStep(
            step.name, step.action, step.next_step, step.on_failure, children
        )

    plan = {
        step.name: step for step in (clone(item, 0, nested=False) for item in steps)
    }
    for step in plan.values():
        for target in (step.next_step, step.on_failure):
            if target is not None and target not in plan:
                raise ValueError("Saga transition target is not a top-level step")

    # Reject cycles in both success and failure routes, even if unreachable.
    visited: set[str] = set()
    for root in plan:
        if root in visited:
            continue
        active: set[str] = {root}
        stack: list[tuple[str, int]] = [(root, 0)]
        while stack:
            name, index = stack[-1]
            targets = (plan[name].next_step, plan[name].on_failure)
            if index == len(targets):
                visited.add(name)
                active.remove(name)
                stack.pop()
                continue
            stack[-1] = (name, index + 1)
            target = targets[index]
            if target is None or target in visited:
                continue
            if target in active:
                raise ValueError("Saga transition graph contains a cycle")
            active.add(target)
            stack.append((target, 0))
    return plan


def _leaf_boundary(
    record: SagaRecord, plan: dict[str, _PlanStep]
) -> tuple[str | None, list[_PlanStep], bool, str | None]:
    """Validate one completed, nonparallel top-level route through a graph."""
    try:
        _interrupted_snapshot_key(record)
        if (
            record.status is not SagaStatus.RUNNING
            or record.error is not None
            or not record.steps
        ):
            raise ValueError("Invalid graph boundary")
        current: str | None = next(iter(plan))
        completed: list[_PlanStep] = []
        terminal_failure = False
        failure_error: str | None = None
        for name, state in record.steps.items():
            if current is None or name != current:
                raise ValueError("Graph route does not match")
            step = plan[current]
            if (
                step.parallel
                or state.status not in (SagaStepStatus.COMPLETED, SagaStepStatus.FAILED)
                or state.attempts != 1
                or state.started_at is None
                or state.completed_at is None
                or state.compensation_reconciliation_id is not None
            ):
                raise ValueError("Graph step is not a completed leaf")
            if state.status is SagaStepStatus.COMPLETED:
                completed.append(step)
                current = step.next_step
            elif step.on_failure is not None:
                current = step.on_failure
            else:
                terminal_failure = True
                failure_error = state.error
                current = None
        return current, completed, terminal_failure, failure_error
    except Exception:  # noqa: BLE001 — invalid snapshots/plans may contain private data
        raise EventStoreError("Invalid graph leaf-boundary snapshot") from None


def _leaf_compensation_boundary(
    record: SagaRecord,
    plan: dict[str, _PlanStep],
    *,
    in_flight: str | None = None,
) -> tuple[list[_PlanStep], list[_PlanStep], bool]:
    """Validate a nonparallel route and its ordered compensation boundary.

    An unlabelled FAILED leaf is classified only when its successor identifies
    exactly one forward transition. A failed compensation additionally requires
    the runner's generic compensation error. Ambiguous transitions fail closed.
    """
    try:
        _interrupted_snapshot_key(record)
        if record.status is not SagaStatus.COMPENSATING or not record.steps:
            raise ValueError("Invalid compensation boundary")
        entries = list(record.steps.items())
        current: str | None = next(iter(plan))
        completed: list[_PlanStep] = []
        pending: list[_PlanStep] = []
        seen_settled = False
        found_in_flight = False
        all_compensated = True
        for index, (name, state) in enumerate(entries):
            if current is None or name != current:
                raise ValueError("Graph route does not match")
            step = plan[current]
            if (
                step.parallel
                or state.attempts != 1
                or state.started_at is None
                or state.completed_at is None
            ):
                raise ValueError("Invalid leaf")
            if index == len(entries) - 1:
                if (
                    state.status is not SagaStepStatus.FAILED
                    or step.on_failure is not None
                    or state.error != record.error
                    or state.compensation_reconciliation_id is not None
                    or name == in_flight
                ):
                    raise ValueError("Invalid terminal failure")
                continue

            following = entries[index + 1][0]
            if state.status is SagaStepStatus.FAILED:
                if state.compensation_reconciliation_id is not None:
                    if state.error != "Saga compensation failed":
                        raise ValueError("Invalid compensation outcome")
                elif following == step.on_failure and following != step.next_step:
                    # No compensation was attempted for a failed forward leaf.
                    current = step.on_failure
                    continue
                elif not (
                    following == step.next_step
                    and following != step.on_failure
                    and state.error == "Saga compensation failed"
                ):
                    raise ValueError("Ambiguous prior failure")
                seen_settled = True
                all_compensated = False
            elif state.status is SagaStepStatus.COMPLETED:
                if seen_settled or state.compensation_reconciliation_id is not None:
                    raise ValueError("Invalid compensation order")
                pending.append(step)
            elif state.status is SagaStepStatus.COMPENSATED:
                seen_settled = True
            elif (
                state.status is SagaStepStatus.COMPENSATING
                and name == in_flight
                and state.compensation_reconciliation_id is None
                and not seen_settled
            ):
                found_in_flight = True
                seen_settled = True
            else:
                raise ValueError("Invalid compensation state")
            completed.append(step)
            current = step.next_step
        if in_flight is not None and not found_in_flight:
            raise ValueError("Missing in-flight compensation")
        return completed, pending, all_compensated
    except Exception:  # noqa: BLE001 — invalid snapshots/plans may contain private data
        raise EventStoreError("Invalid graph compensation-boundary snapshot") from None


def _record_group_intent(step: _PlanStep, record: SagaRecord) -> SagaStepRecord:
    """Reserve a whole parallel subtree before any of its tasks are launched.

    A RUNNING record is intent, not evidence a task was scheduled or invoked.
    Only the parent task writes checkpoints; children mutate local state until
    their group has joined, avoiding concurrent use of the checkpoint baseline.
    """
    started = datetime.now(UTC)
    stack = [step]
    while stack:
        node = stack.pop()
        record.steps[node.name] = SagaStepRecord(
            node.name, status=SagaStepStatus.RUNNING, started_at=started, attempts=1
        )
        stack.extend(reversed(node.parallel))
    return record.steps[step.name]


def _valid_result(result: Any) -> bool:
    return (
        isinstance(result, SagaStepResult)
        and type(result.success) is bool
        and isinstance(result.output, dict)
        and (result.error is None or isinstance(result.error, str))
    )


class SagaOrchestrator:
    """Run validated graphs in process; storage is not an execution lease."""

    def __init__(self, store: SagaStore | None = None) -> None:
        """Create an orchestrator, optionally with a durable saga store."""
        self._store: SagaStore = store if store is not None else InMemorySagaStore()
        self._definitions: dict[str, dict[str, _PlanStep]] = {}
        self._versions: dict[str, str | None] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._lifecycle = SagaLifecycle(self._background_tasks)
        self._active_ids: set[str] = set()

    def define(
        self,
        saga_name: str,
        steps: list[OrchestratedStep],
        *,
        version: str | None = None,
    ) -> None:
        """Validate and snapshot a plan with an optional operator-managed version."""
        if not _valid_version(version):
            raise ValueError("Invalid saga definition version")
        plan = _make_plan(saga_name, steps)
        self._definitions[saga_name] = plan
        self._versions[saga_name] = version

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
    ) -> str:
        """Admit a record and start an in-process task with the pinned plan."""
        token = self._lifecycle.begin()
        try:
            return await self._start(saga_name, data)
        finally:
            self._lifecycle.finish(token)

    async def _start(self, saga_name: str, data: dict[str, Any] | None) -> str:
        if saga_name not in self._definitions:
            raise KeyError(f"No saga definition for '{saga_name}'")
        plan = self._definitions[saga_name]
        if data is not None and type(data) is not dict:
            raise ValueError("saga data must be a plain JSON object or None")
        try:
            snapshot = snapshot_json(data) if data is not None else {}
        except (TypeError, ValueError, RecursionError):
            raise ValueError("saga data must be a plain JSON object") from None
        saga_id = str(uuid4())
        record = SagaRecord(
            saga_id=saga_id,
            saga_name=saga_name,
            status=SagaStatus.PENDING,
            data=snapshot,
            runner_kind="graph",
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

            coro = self._execute(saga_id, saga_name, plan, fingerprint)
            try:
                task = create_tracked_task(
                    coro, self._background_tasks, name=f"saga_{saga_id}"
                )
                task.add_done_callback(lambda _: self._active_ids.discard(saga_id))
                self._lifecycle.track(task)
            except BaseException:  # noqa: BLE001 — closes a coroutine that was created but never awaited
                if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                    coro.close()
                raise
            launched = True
            return saga_id
        finally:
            if not launched:
                self._active_ids.discard(saga_id)

    async def recover_pending(
        self, saga_id: str, *, confirm_fenced: bool, confirm_compatible: bool
    ) -> None:
        """Run a pristine pending graph after externally fenced reconciliation.

        Confirmations cannot establish record provenance or definition identity.
        Other workers and writers must remain fenced throughout recovery.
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
            plan = self._definitions.get(record.saga_name)
            if plan is None:
                raise EventStoreError("Saga definition not registered")
            _check_recovery_provenance(
                record, "graph", self._versions[record.saga_name]
            )
            checkpoint = await _claim_for_execution(self._store, record)
            await self._execute_record(record, plan, checkpoint)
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
                plan = self._definitions.get(record.saga_name)
                if plan is None:
                    raise EventStoreError("Saga definition not registered")
                _check_recovery_provenance(
                    record, "graph", self._versions[record.saga_name]
                )
                checkpoint = await _checkpoint_unstarted_recovery(self._store, record)
                await self._execute_record(record, plan, checkpoint)
            finally:
                self._active_ids.discard(record.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def reconcile_leaf_action(
        self,
        expected: SagaRecord,
        step_name: str,
        output: dict[str, Any],
        *,
        succeeded: bool,
        error: str | None,
        reconciliation_id: str,
        confirm_fenced: bool,
        confirm_compatible: bool,
        confirm_reconciled: bool,
        confirm_outcome_verified: bool,
    ) -> bool:
        """Record a verified graph leaf outcome without invoking effects.

        External fencing and independent verification are mandatory; a label
        is not a fence or proof. False means snapshot mismatch, while errors
        and cancellation can follow commit. Recovery is a separate operation.
        """
        token = self._lifecycle.begin()
        try:
            if (
                confirm_fenced is not True
                or confirm_compatible is not True
                or confirm_reconciled is not True
                or confirm_outcome_verified is not True
            ):
                raise ValueError(
                    "Fencing, compatibility, reconciliation and outcome must be confirmed"
                )
            try:
                prior = deepcopy(expected)
                _interrupted_snapshot_key(prior)
                if (
                    prior.status is not SagaStatus.RUNNING
                    or prior.error is not None
                    or type(step_name) is not str
                    or not step_name.strip()
                    or not prior.steps
                    or next(reversed(prior.steps)) != step_name
                    or type(succeeded) is not bool
                    or type(output) is not dict
                    or (error is not None and type(error) is not str)
                    or reconciliation_id is None
                    or not _valid_version(reconciliation_id)
                ):
                    raise ValueError("Invalid reconciliation")
                step_name.encode("utf-8")
                if error is not None:
                    error.encode("utf-8")
                step = prior.steps[step_name]
                if (
                    step.status is not SagaStepStatus.RUNNING
                    or step.started_at is None
                    or step.completed_at is not None
                    or step.attempts != 1
                    or step.output
                    or step.error is not None
                    or step.reconciliation_id is not None
                    or step.compensation_reconciliation_id is not None
                ):
                    raise ValueError("Invalid interrupted leaf")
                output_copy = snapshot_json(output)
                updated = deepcopy(prior)
                now = datetime.now(UTC)
                previous = prior.updated_at
                if previous.tzinfo is None:
                    previous = previous.replace(tzinfo=UTC)
                else:
                    previous = previous.astimezone(UTC)
                updated.updated_at = max(now, previous + timedelta(microseconds=1))
                step = updated.steps[step_name]
                step.status = (
                    SagaStepStatus.COMPLETED if succeeded else SagaStepStatus.FAILED
                )
                step.output = output_copy
                step.error = error
                step.completed_at = now  # Reconciliation time, not effect time.
                step.reconciliation_id = reconciliation_id
                _checkpoint_pair(prior, updated)
            except Exception:  # noqa: BLE001 — untrusted data may be sensitive
                raise EventStoreError("Invalid graph leaf reconciliation") from None
            if prior.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(prior.saga_id)
            try:
                plan = self._definitions.get(prior.saga_name)
                if plan is None:
                    raise EventStoreError("Saga definition not registered")
                _check_recovery_provenance(
                    prior, "graph", self._versions[prior.saga_name]
                )
                _leaf_boundary(updated, plan)
                _raise_if_cancel_requested()
                try:
                    result = await self._store.save_checkpoint(
                        deepcopy(prior), deepcopy(updated)
                    )
                    _raise_if_cancel_requested()
                except Exception:  # noqa: BLE001 — adapter error may follow commit
                    raise EventStoreError(
                        "Graph leaf reconciliation failed; outcome unknown"
                    ) from None
                if type(result) is not bool:
                    raise EventStoreError(
                        "Invalid reconciliation acknowledgement; outcome unknown"
                    )
                return result
            finally:
                self._active_ids.discard(prior.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def recover_leaf_boundary(
        self,
        expected: SagaRecord,
        *,
        confirm_fenced: bool,
        confirm_compatible: bool,
        confirm_reconciled: bool,
        confirm_context: bool,
        reconstructed_context: SagaContext | None = None,
    ) -> None:
        """Resume a recorded nonparallel graph route after operator review.

        The operator must fence all writers, reconcile effects, and verify that
        reconstructed context and the pinned graph are compatible. This does not
        resume in-flight or previously recorded parallel steps and is not a lease.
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
            except Exception:  # noqa: BLE001 — snapshot/copy errors may be sensitive
                raise EventStoreError("Invalid graph leaf-boundary snapshot") from None
            context = _snapshot_recovery_context(record, reconstructed_context)
            if record.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(record.saga_id)
            try:
                plan = self._definitions.get(record.saga_name)
                if plan is None:
                    raise EventStoreError("Saga definition not registered")
                _check_recovery_provenance(
                    record, "graph", self._versions[record.saga_name]
                )
                boundary = _leaf_boundary(record, plan)
                checkpoint = _SagaCheckpoint(self._store, record)
                await checkpoint.save(record)
                await self._execute_record(
                    record,
                    plan,
                    checkpoint,
                    boundary=boundary,
                    recovery_context=context,
                )
            finally:
                self._active_ids.discard(record.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def reconcile_leaf_compensation(
        self,
        expected: SagaRecord,
        step_name: str,
        *,
        succeeded: bool,
        reconciliation_id: str,
        confirm_fenced: bool,
        confirm_compatible: bool,
        confirm_reconciled: bool,
        confirm_outcome_verified: bool,
    ) -> bool:
        """Record an operator-verified in-flight leaf compensation outcome.

        External fencing and independent verification remain mandatory. The
        label is an assertion, not a fence or proof; recovery is separate.
        False means snapshot mismatch; errors and cancellation can follow commit.
        """
        token = self._lifecycle.begin()
        try:
            if (
                confirm_fenced is not True
                or confirm_compatible is not True
                or confirm_reconciled is not True
                or confirm_outcome_verified is not True
            ):
                raise ValueError(
                    "Fencing, compatibility, reconciliation and outcome must be confirmed"
                )
            try:
                prior = deepcopy(expected)
                _interrupted_snapshot_key(prior)
                if (
                    prior.status is not SagaStatus.COMPENSATING
                    or type(step_name) is not str
                    or not step_name.strip()
                    or type(succeeded) is not bool
                    or reconciliation_id is None
                    or not _valid_version(reconciliation_id)
                    or len(prior.steps) < 2
                    or step_name not in prior.steps
                    or next(reversed(prior.steps)) == step_name
                ):
                    raise ValueError("Invalid reconciliation")
                step_name.encode("utf-8")
                step = prior.steps[step_name]
                if (
                    step.status is not SagaStepStatus.COMPENSATING
                    or step.compensation_reconciliation_id is not None
                ):
                    raise ValueError("Invalid in-flight compensation")
                updated = deepcopy(prior)
                previous = prior.updated_at
                if previous.tzinfo is None:
                    previous = previous.replace(tzinfo=UTC)
                else:
                    previous = previous.astimezone(UTC)
                updated.updated_at = max(
                    datetime.now(UTC), previous + timedelta(microseconds=1)
                )
                step = updated.steps[step_name]
                step.status = (
                    SagaStepStatus.COMPENSATED if succeeded else SagaStepStatus.FAILED
                )
                if not succeeded:
                    step.error = "Saga compensation failed"
                step.compensation_reconciliation_id = reconciliation_id
                _checkpoint_pair(prior, updated)
            except Exception:  # noqa: BLE001 — untrusted data may be sensitive
                raise EventStoreError(
                    "Invalid graph compensation reconciliation"
                ) from None
            if prior.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(prior.saga_id)
            try:
                plan = self._definitions.get(prior.saga_name)
                if plan is None:
                    raise EventStoreError("Saga definition not registered")
                _check_recovery_provenance(
                    prior, "graph", self._versions[prior.saga_name]
                )
                _leaf_compensation_boundary(prior, plan, in_flight=step_name)
                _leaf_compensation_boundary(updated, plan)
                _raise_if_cancel_requested()
                try:
                    result = await self._store.save_checkpoint(
                        deepcopy(prior), deepcopy(updated)
                    )
                    _raise_if_cancel_requested()
                except Exception:  # noqa: BLE001 — adapter error may follow commit
                    raise EventStoreError(
                        "Graph compensation reconciliation failed; outcome unknown"
                    ) from None
                if type(result) is not bool:
                    raise EventStoreError(
                        "Invalid reconciliation acknowledgement; outcome unknown"
                    )
                return result
            finally:
                self._active_ids.discard(prior.saga_id)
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
        """Resume a settled, nonparallel graph compensation boundary.

        The operator must externally fence all writers, reconcile effects and
        verify graph and context compatibility. This is not an ongoing lease.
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
            except Exception:  # noqa: BLE001 — snapshot/copy errors may be sensitive
                raise EventStoreError(
                    "Invalid graph compensation-boundary snapshot"
                ) from None
            context = _snapshot_recovery_context(record, reconstructed_context)
            if record.saga_id in self._active_ids:
                raise EventStoreError("Saga ID already exists or is active")
            self._active_ids.add(record.saga_id)
            try:
                plan = self._definitions.get(record.saga_name)
                if plan is None:
                    raise EventStoreError("Saga definition not registered")
                _check_recovery_provenance(
                    record, "graph", self._versions[record.saga_name]
                )
                completed, pending, all_compensated = _leaf_compensation_boundary(
                    record, plan
                )
                checkpoint = _SagaCheckpoint(self._store, record)
                await checkpoint.save(record)
                ctx = (
                    context
                    if context is not None
                    else SagaContext(
                        record.saga_id, record.saga_name, dict(record.data)
                    )
                )
                if context is None:
                    ctx.step_results.update(
                        (step.name, record.steps[step.name].output)
                        for step in completed
                    )
                await self._compensate(
                    pending, ctx, record, checkpoint, all_compensated=all_compensated
                )
            finally:
                self._active_ids.discard(record.saga_id)
        finally:
            self._lifecycle.finish(token)

    async def _execute(
        self,
        saga_id: str,
        saga_name: str,
        plan: dict[str, _PlanStep],
        admitted: tuple[str, str, str, datetime, str | None, str | None] | None = None,
    ) -> None:
        try:
            record = deepcopy(await self._store.load(saga_id))
        except Exception:  # noqa: BLE001 — store and copy errors may contain private data
            raise EventStoreError("Could not load saga for execution") from None
        if record is None:
            raise EventStoreError("Saga is missing or not pristine pending")
        if (
            not _pristine_pending(record)
            or record.saga_id != saga_id
            or record.saga_name != saga_name
        ):
            raise EventStoreError("Invalid saga identity or pending state")
        if admitted is not None and _admission_fingerprint(record) != admitted:
            raise EventStoreError("Loaded saga does not match admission")
        checkpoint = await _claim_for_execution(self._store, record)
        await self._execute_record(record, plan, checkpoint)

    async def _execute_record(
        self,
        record: SagaRecord,
        plan: dict[str, _PlanStep],
        checkpoint: _SagaCheckpoint,
        *,
        boundary: tuple[str | None, list[_PlanStep], bool, str | None] | None = None,
        recovery_context: SagaContext | None = None,
    ) -> None:
        ctx = (
            recovery_context
            if recovery_context is not None
            else SagaContext(record.saga_id, record.saga_name, dict(record.data))
        )
        current: str | None = next(iter(plan))
        completed: list[_PlanStep] = []
        if boundary is not None:
            current, completed, terminal_failure, failure_error = boundary
            if recovery_context is None:
                ctx.step_results.update(
                    (step.name, record.steps[step.name].output) for step in completed
                )
            if terminal_failure:
                record.error = failure_error
                await self._compensate(completed, ctx, record, checkpoint)
                return

        while current is not None:
            step = plan[current]
            state = _record_group_intent(step, record)
            await checkpoint.save(record)
            result = await self._run_step(step, ctx, record, completed, state)
            await checkpoint.save(record)
            if result.success:
                current = step.next_step
            elif step.on_failure is not None:
                current = step.on_failure
            else:
                record.error = result.error
                await self._compensate(completed, ctx, record, checkpoint)
                return

        record.status = SagaStatus.COMPLETED
        record.completed_at = datetime.now(UTC)
        await checkpoint.save(record)

    async def _run_step(
        self,
        step: _PlanStep,
        ctx: SagaContext,
        record: SagaRecord,
        completed: list[_PlanStep],
        state: SagaStepRecord,
    ) -> SagaStepResult:
        _raise_if_cancel_requested()
        if step.parallel:
            tasks: list[asyncio.Task[SagaStepResult]] = []
            try:
                for child in step.parallel:
                    coro = self._run_step(
                        child, ctx, record, completed, record.steps[child.name]
                    )
                    try:
                        tasks.append(asyncio.create_task(coro))
                    except BaseException:  # noqa: BLE001 — the coroutine never started; closing it keeps asyncio from warning
                        coro.close()
                        raise
                results = await asyncio.shield(
                    asyncio.gather(*tasks, return_exceptions=True)
                )
            finally:
                for task in tasks:
                    if not task.done() and not task.cancelling():
                        task.cancel()
                joined = asyncio.gather(*tasks, return_exceptions=True)
                interrupted = False
                while not joined.done():
                    try:
                        await asyncio.shield(joined)
                    except asyncio.CancelledError:
                        interrupted = True
                joined.result()
                if interrupted:
                    raise asyncio.CancelledError
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            combined: dict[str, Any] = {}
            for result in results:
                assert isinstance(result, SagaStepResult)
                if result.success:
                    combined.update(result.output)
            ok = all(
                isinstance(result, SagaStepResult) and result.success
                for result in results
            )
            state.completed_at = datetime.now(UTC)
            state.output = combined
            if not ok:
                state.status = SagaStepStatus.FAILED
                state.error = "Parallel saga step failed"
                return SagaStepResult.fail(state.error)
            state.status = SagaStepStatus.COMPLETED
            ctx.step_results[step.name] = combined
            return SagaStepResult.Ok(combined)

        try:
            leaf_result: Any = await step.action.execute(ctx)
            _raise_if_cancel_requested()
            if not _valid_result(leaf_result):
                leaf_result = SagaStepResult.fail("Invalid saga step result")
        except Exception:  # noqa: BLE001 — isolate untrusted action exceptions without storing details
            leaf_result = SagaStepResult.fail("Saga step failed")
        state.completed_at = datetime.now(UTC)
        state.status = (
            SagaStepStatus.COMPLETED if leaf_result.success else SagaStepStatus.FAILED
        )
        state.output = leaf_result.output
        state.error = leaf_result.error
        if leaf_result.success:
            # No await between observing success and recording completion order.
            completed.append(step)
            ctx.step_results[step.name] = leaf_result.output
        return cast("SagaStepResult", leaf_result)

    async def _compensate(
        self,
        completed: list[_PlanStep],
        ctx: SagaContext,
        record: SagaRecord,
        checkpoint: _SagaCheckpoint,
        *,
        all_compensated: bool = True,
    ) -> None:
        record.status = SagaStatus.COMPENSATING
        await checkpoint.save(record)
        for step in reversed(completed):
            _raise_if_cancel_requested()
            state = record.steps[step.name]
            state.status = SagaStepStatus.COMPENSATING
            await checkpoint.save(record)
            try:
                result: Any = await step.action.compensate(ctx)
                _raise_if_cancel_requested()
                success = _valid_result(result) and result.success
            except Exception:  # noqa: BLE001 — attempt remaining compensations
                success = False
            state.status = (
                SagaStepStatus.COMPENSATED if success else SagaStepStatus.FAILED
            )
            if not success:
                state.error = "Saga compensation failed"
                all_compensated = False
            await checkpoint.save(record)
        record.status = SagaStatus.COMPENSATED if all_compensated else SagaStatus.FAILED
        record.completed_at = datetime.now(UTC)
        await checkpoint.save(record)
