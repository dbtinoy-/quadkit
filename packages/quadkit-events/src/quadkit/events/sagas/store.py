"""SagaProtocol storage interfaces."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import TypeGuard

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.types import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
)
from quadkit.serialization.strict_json import snapshot_json, strict_json_dumps


def _valid_version(version: object) -> bool:
    if version is None:
        return True
    if type(version) is not str or not version.strip() or len(version) > 128:
        return False
    try:
        version.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_provenance(record: SagaRecord) -> bool:
    return (
        (
            record.runner_kind is None
            or (
                type(record.runner_kind) is str
                and record.runner_kind in ("sequential", "graph")
            )
        )
        and _valid_version(record.definition_version)
        and (record.runner_kind is not None or record.definition_version is None)
    )


def _check_recovery_provenance(
    record: SagaRecord, kind: str, version: str | None
) -> None:
    if record.runner_kind is not None and record.runner_kind != kind:
        raise EventStoreError("Saga runner kind does not match")
    if record.definition_version is not None and record.definition_version != version:
        raise EventStoreError("Saga definition version does not match")


def _pristine_pending(record: object) -> TypeGuard[SagaRecord]:
    return (
        type(record) is SagaRecord
        and type(record.saga_id) is str
        and bool(record.saga_id.strip())
        and len(record.saga_id) <= 255
        and type(record.saga_name) is str
        and bool(record.saga_name.strip())
        and len(record.saga_name) <= 255
        and _valid_provenance(record)
        and record.status is SagaStatus.PENDING
        and type(record.data) is dict
        and type(record.steps) is dict
        and not record.steps
        and record.error is None
        and record.completed_at is None
        and isinstance(record.created_at, datetime)
        and isinstance(record.updated_at, datetime)
    )


def _admission_fingerprint(
    record: SagaRecord,
) -> tuple[str, str, str, datetime, str | None, str | None]:
    """Pin identity, input and creation time across admission and initial load."""
    if not _pristine_pending(record) or type(record.created_at) is not datetime:
        raise EventStoreError("Invalid admitted saga snapshot")
    try:
        created = record.created_at
        if created.tzinfo is not None:
            created = created.astimezone(UTC).replace(tzinfo=None)
        return (
            record.saga_id,
            record.saga_name,
            strict_json_dumps(record.data),
            created,
            record.runner_kind,
            record.definition_version,
        )
    except Exception:  # noqa: BLE001 — input may be sensitive
        raise EventStoreError("Invalid admitted saga snapshot") from None


class SagaStore:
    """Abstract interface for persisting saga state."""

    async def create(self, record: SagaRecord) -> bool:
        """Atomically insert if absent; return False without replacing existing state."""
        raise NotImplementedError

    async def claim_pending(self, expected: SagaRecord) -> bool:
        """Atomically compare pristine state, including provenance, and mark RUNNING.

        False means the comparison did not match; failures can follow a commit.
        Custom stores must implement this before use with either saga runner.
        """
        raise NotImplementedError

    async def save_checkpoint(self, expected: SagaRecord, updated: SagaRecord) -> bool:
        """Atomically compare an active snapshot and commit one newer checkpoint.

        Exactly True means the update committed; False means a mismatch. Errors
        and cancellation can follow commit. This is not an execution lease.
        """
        raise NotImplementedError

    async def mark_interrupted_failed(self, expected: SagaRecord) -> bool:
        """Atomically compare the interrupted snapshot, including provenance, and fail it.

        A true acknowledgement must mean committed. False means mismatch;
        exceptions and cancellation can follow commit. This is not a fence.
        """
        raise NotImplementedError

    async def save(self, record: SagaRecord) -> None:
        """Persist a saga record."""
        raise NotImplementedError

    async def load(self, saga_id: str) -> SagaRecord | None:
        """Load a saga record by ID."""
        raise NotImplementedError

    async def list_by_name(self, saga_name: str) -> list[SagaRecord]:
        """List all records for a saga name."""
        raise NotImplementedError

    async def delete(self, saga_id: str) -> bool:
        """Delete a saga record."""
        raise NotImplementedError


def _interrupted_snapshot_key(record: object) -> tuple:
    """Validate and encode comparable interrupted state without running hooks."""
    if (
        type(record) is not SagaRecord
        or type(record.saga_id) is not str
        or not record.saga_id.strip()
        or len(record.saga_id) > 255
        or type(record.saga_name) is not str
        or not record.saga_name.strip()
        or len(record.saga_name) > 255
        or not _valid_provenance(record)
        or type(record.status) is not SagaStatus
        or record.status not in (SagaStatus.RUNNING, SagaStatus.COMPENSATING)
        or type(record.data) is not dict
        or type(record.steps) is not dict
        or type(record.created_at) is not datetime
        or type(record.updated_at) is not datetime
        or record.completed_at is not None
        or (record.error is not None and type(record.error) is not str)
    ):
        raise EventStoreError("Invalid interrupted saga snapshot")
    try:
        data = strict_json_dumps(record.data)
        steps = []
        for name, step in record.steps.items():
            if (
                type(name) is not str
                or not name.strip()
                or type(step) is not SagaStepRecord
                or type(step.step_name) is not str
                or step.step_name != name
                or type(step.status) is not SagaStepStatus
                or (
                    step.started_at is not None
                    and type(step.started_at) is not datetime
                )
                or (
                    step.completed_at is not None
                    and type(step.completed_at) is not datetime
                )
                or type(step.output) is not dict
                or (step.error is not None and type(step.error) is not str)
                or type(step.attempts) is not int
                or step.attempts < 0
                or not _valid_version(step.reconciliation_id)
                or not _valid_version(step.compensation_reconciliation_id)
            ):
                raise ValueError("Invalid saga step")
            steps.append(
                (
                    name,
                    step.status,
                    step.started_at.isoformat() if step.started_at else None,
                    step.completed_at.isoformat() if step.completed_at else None,
                    strict_json_dumps(step.output),
                    step.error,
                    step.attempts,
                    step.reconciliation_id,
                    step.compensation_reconciliation_id,
                )
            )
        return (
            record.saga_id,
            record.saga_name,
            record.status,
            data,
            tuple(steps),
            record.created_at,
            record.updated_at,
            record.error,
            record.runner_kind,
            record.definition_version,
        )
    except Exception:  # noqa: BLE001 — snapshot content and errors may be sensitive
        raise EventStoreError("Invalid interrupted saga snapshot") from None


def _checkpoint_pair(expected: SagaRecord, updated: SagaRecord) -> tuple:
    """Validate active-to-next state and return the expected comparison key."""
    expected_key = _interrupted_snapshot_key(expected)
    if type(updated) is not SagaRecord or type(updated.status) is not SagaStatus:
        raise EventStoreError("Invalid saga checkpoint")
    allowed = {
        SagaStatus.RUNNING: (
            SagaStatus.RUNNING,
            SagaStatus.COMPENSATING,
            SagaStatus.COMPLETED,
            SagaStatus.FAILED,
        ),
        SagaStatus.COMPENSATING: (
            SagaStatus.COMPENSATING,
            SagaStatus.COMPENSATED,
            SagaStatus.FAILED,
        ),
    }
    if updated.status not in allowed[expected.status]:
        raise EventStoreError("Invalid saga checkpoint transition")
    if updated.completed_at is not None and type(updated.completed_at) is not datetime:
        raise EventStoreError("Invalid saga checkpoint")
    if (
        updated.status in (SagaStatus.RUNNING, SagaStatus.COMPENSATING)
        and updated.completed_at is not None
    ):
        raise EventStoreError("Invalid saga checkpoint")
    try:
        normalized = deepcopy(updated)
        normalized.status = expected.status
        normalized.completed_at = None
        _interrupted_snapshot_key(normalized)
        if (
            expected.saga_id != updated.saga_id
            or expected.saga_name != updated.saga_name
            or expected.created_at != updated.created_at
            or expected.runner_kind != updated.runner_kind
            or expected.definition_version != updated.definition_version
        ):
            raise ValueError("Immutable checkpoint fields changed")

        def utc_naive(value: datetime) -> datetime:
            return (
                value
                if value.tzinfo is None
                else value.astimezone(UTC).replace(tzinfo=None)
            )

        if utc_naive(updated.updated_at) <= utc_naive(expected.updated_at):
            raise ValueError("Checkpoint time must advance")
        return expected_key
    except Exception:  # noqa: BLE001 — content and copy errors may be sensitive
        raise EventStoreError("Invalid saga checkpoint") from None


async def abandon_interrupted(
    store: SagaStore,
    expected: SagaRecord,
    *,
    confirm_fenced: bool,
    confirm_reconciled: bool,
) -> bool:
    """Mark an observed RUNNING/COMPENSATING snapshot FAILED without replay.

    The operator must fence all writers and reconcile external effects first.
    False is a snapshot mismatch; errors and cancellation may follow commit.
    This neither undoes effects nor resumes actions or compensations.
    """
    if confirm_fenced is not True or confirm_reconciled is not True:
        raise ValueError("External fencing and effect reconciliation must be confirmed")
    try:
        snapshot = deepcopy(expected)
        _interrupted_snapshot_key(snapshot)
    except Exception:  # noqa: BLE001 — untrusted copy hooks may reveal sensitive data
        raise EventStoreError("Invalid interrupted saga snapshot") from None
    try:
        result = await store.mark_interrupted_failed(snapshot)
    except Exception:  # noqa: BLE001 — adapter errors may follow commit and leak data
        raise EventStoreError("Saga abandonment failed; outcome unknown") from None
    if type(result) is not bool:
        raise EventStoreError(
            "Invalid saga abandonment acknowledgement; outcome unknown"
        )
    return result


async def reconcile_sequential_step_completed(
    store: SagaStore,
    expected: SagaRecord,
    step_name: str,
    output: dict,
    *,
    reconciliation_id: str,
    confirm_fenced: bool,
    confirm_compatible: bool,
    confirm_reconciled: bool,
    confirm_effect_complete: bool,
) -> bool:
    """Record an operator-verified success without running actions or compensation.

    External fencing, compatible provenance and reconciliation are mandatory.
    The label is unverified evidence, not authentication or an effect fence.
    False means snapshot mismatch; errors or cancellation can follow commit.
    """
    if (
        confirm_fenced is not True
        or confirm_compatible is not True
        or confirm_reconciled is not True
        or confirm_effect_complete is not True
    ):
        raise ValueError(
            "Fencing, compatibility, reconciliation and success must be confirmed"
        )
    try:
        prior = deepcopy(expected)
        _interrupted_snapshot_key(prior)
        if (
            prior.status is not SagaStatus.RUNNING
            or prior.runner_kind not in (None, "sequential")
            or prior.error is not None
            or type(step_name) is not str
            or not step_name.strip()
            or not prior.steps
            or next(reversed(prior.steps)) != step_name
            or type(output) is not dict
            or reconciliation_id is None
            or not _valid_version(reconciliation_id)
        ):
            raise ValueError("Invalid reconciliation")
        step_name.encode("utf-8")
        for name, step in prior.steps.items():
            if (
                step.started_at is None
                or step.attempts < 1
                or step.error is not None
                or step.compensation_reconciliation_id is not None
            ):
                raise ValueError("Invalid step")
            if name == step_name:
                if (
                    step.status is not SagaStepStatus.RUNNING
                    or step.completed_at is not None
                    or step.output
                    or step.reconciliation_id is not None
                ):
                    raise ValueError("Invalid interrupted step")
            elif (
                step.status is not SagaStepStatus.COMPLETED or step.completed_at is None
            ):
                raise ValueError("Invalid preceding step")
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
        step.status = SagaStepStatus.COMPLETED
        step.completed_at = (
            now  # Reconciliation time, not the action's completion time.
        )
        step.output = output_copy
        step.reconciliation_id = reconciliation_id
        _checkpoint_pair(prior, updated)
    except Exception:  # noqa: BLE001 — snapshot, payload and copy errors may be private
        raise EventStoreError("Invalid sequential step reconciliation") from None
    _raise_if_cancel_requested()
    try:
        result = await store.save_checkpoint(deepcopy(prior), deepcopy(updated))
        _raise_if_cancel_requested()
    except Exception:  # noqa: BLE001 — adapter errors may be private and follow commit
        raise EventStoreError(
            "Saga step reconciliation failed; outcome unknown"
        ) from None
    if type(result) is not bool:
        raise EventStoreError("Invalid reconciliation acknowledgement; outcome unknown")
    return result


async def reconcile_sequential_compensation(
    store: SagaStore,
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
    """Record an operator-attested compensation outcome without invoking effects.

    External fencing and independent reconciliation are mandatory. The label
    is unverified, not an audit trail or a fence. False means snapshot mismatch;
    errors or cancellation may follow commit.
    """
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
            or prior.runner_kind not in (None, "sequential")
            or type(step_name) is not str
            or not step_name.strip()
            or type(succeeded) is not bool
            or reconciliation_id is None
            or not _valid_version(reconciliation_id)
            or len(prior.steps) < 2
            or step_name not in prior.steps
        ):
            raise ValueError("Invalid compensation reconciliation")
        step_name.encode("utf-8")
        items = list(prior.steps.items())
        failed = items[-1][1]
        if (
            failed.status is not SagaStepStatus.FAILED
            or failed.error != prior.error
            or failed.output
            or failed.reconciliation_id is not None
            or failed.compensation_reconciliation_id is not None
            or items[-1][0] == step_name
            or any(
                step.attempts < 1
                or step.started_at is None
                or step.completed_at is None
                for _, step in items
            )
        ):
            raise ValueError("Invalid failed action")
        seen_target = False
        for name, step in items[:-1]:
            if name == step_name:
                if (
                    seen_target
                    or step.status is not SagaStepStatus.COMPENSATING
                    or step.error is not None
                    or step.compensation_reconciliation_id is not None
                ):
                    raise ValueError("Invalid in-flight compensation")
                seen_target = True
            elif not seen_target:
                if (
                    step.status is not SagaStepStatus.COMPLETED
                    or step.error is not None
                    or step.compensation_reconciliation_id is not None
                ):
                    raise ValueError("Invalid pending compensation")
            elif step.status is SagaStepStatus.COMPENSATED:
                if step.error is not None:
                    raise ValueError("Invalid completed compensation")
            elif step.status is SagaStepStatus.FAILED:
                if step.error != "Saga compensation failed":
                    raise ValueError("Invalid failed compensation")
            else:
                raise ValueError("Invalid compensation suffix")
        if not seen_target:
            raise ValueError("Missing compensation")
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
        step.status = SagaStepStatus.COMPENSATED if succeeded else SagaStepStatus.FAILED
        step.error = None if succeeded else "Saga compensation failed"
        step.compensation_reconciliation_id = reconciliation_id
        _checkpoint_pair(prior, updated)
    except Exception:  # noqa: BLE001 — snapshot and copy errors may be private
        raise EventStoreError(
            "Invalid sequential compensation reconciliation"
        ) from None
    _raise_if_cancel_requested()
    try:
        result = await store.save_checkpoint(deepcopy(prior), deepcopy(updated))
        _raise_if_cancel_requested()
    except Exception:  # noqa: BLE001 — adapter errors may be private and follow commit
        raise EventStoreError(
            "Saga compensation reconciliation failed; outcome unknown"
        ) from None
    if type(result) is not bool:
        raise EventStoreError("Invalid reconciliation acknowledgement; outcome unknown")
    return result


def _raise_if_cancel_requested() -> None:
    """Do not proceed when an awaited adapter swallowed task cancellation."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


class _SagaCheckpoint:
    """Retain a detached last committed active snapshot for one execution."""

    def __init__(self, store: SagaStore, expected: SagaRecord) -> None:
        self._store = store
        self._expected = deepcopy(expected)

    async def save(self, record: SagaRecord) -> None:
        """Advance from the last acknowledged snapshot, stopping on uncertainty."""
        _raise_if_cancel_requested()
        try:
            previous = self._expected.updated_at
            if previous.tzinfo is None:
                previous = previous.replace(tzinfo=UTC)
            else:
                previous = previous.astimezone(UTC)
            following = deepcopy(record)
            following.updated_at = max(
                datetime.now(UTC), previous + timedelta(microseconds=1)
            )
            # Do not lend the retained snapshots to an untrusted adapter.
            result = await self._store.save_checkpoint(
                deepcopy(self._expected), deepcopy(following)
            )
            _raise_if_cancel_requested()
        except Exception:  # noqa: BLE001 — adapter/copy errors may be private or follow commit
            raise EventStoreError("Saga checkpoint failed; outcome unknown") from None
        if type(result) is not bool:
            raise EventStoreError(
                "Invalid saga checkpoint acknowledgement; outcome unknown"
            )
        if not result:
            raise EventStoreError("Saga checkpoint did not match")
        self._expected = following
        record.updated_at = following.updated_at


def _unstarted_recovery_snapshot(expected: SagaRecord) -> SagaRecord:
    """Detach and validate an operator-observed RUNNING/no-step snapshot."""
    try:
        snapshot = deepcopy(expected)
        _interrupted_snapshot_key(snapshot)
        if (
            snapshot.status is not SagaStatus.RUNNING
            or snapshot.steps
            or snapshot.error is not None
        ):
            raise ValueError("Saga is not unstarted")
        return snapshot
    except Exception:  # noqa: BLE001 — snapshot/copy errors may disclose private data
        raise EventStoreError("Invalid unstarted saga snapshot") from None


async def _checkpoint_unstarted_recovery(
    store: SagaStore, record: SagaRecord
) -> _SagaCheckpoint:
    """Conditionally advance an operator-supplied snapshot before any setup."""
    checkpoint = _SagaCheckpoint(store, record)
    await checkpoint.save(record)
    return checkpoint


async def _claim_for_execution(store: SagaStore, record: SagaRecord) -> _SagaCheckpoint:
    """Claim, establish a matching running baseline, then probe checkpoint support."""
    _raise_if_cancel_requested()
    try:
        fingerprint = _admission_fingerprint(record)
        claimed = await store.claim_pending(deepcopy(record))
        _raise_if_cancel_requested()
    except Exception:  # noqa: BLE001 — errors can contain data and follow a commit
        raise EventStoreError("Saga claim failed; outcome unknown") from None
    if type(claimed) is not bool:
        raise EventStoreError("Invalid saga claim acknowledgement; outcome unknown")
    if not claimed:
        raise EventStoreError("Saga pending claim did not match")
    try:
        loaded = deepcopy(await store.load(record.saga_id))
        _raise_if_cancel_requested()
        if type(loaded) is not SagaRecord or loaded.status is not SagaStatus.RUNNING:
            raise ValueError("Claimed saga is not running")
        _interrupted_snapshot_key(loaded)
        pending = deepcopy(loaded)
        pending.status = SagaStatus.PENDING
        if _admission_fingerprint(pending) != fingerprint:
            raise ValueError("Claimed saga identity changed")
        record.status = SagaStatus.RUNNING
        record.updated_at = loaded.updated_at
        checkpoint = _SagaCheckpoint(store, loaded)
    except Exception:  # noqa: BLE001 — invalid or ambiguous post-claim reads may leak data
        raise EventStoreError("Could not establish saga checkpoint baseline") from None
    # Verify the committed checkpoint contract before setup/actions. This may
    # itself commit before a lost response; do not execute on uncertainty.
    await checkpoint.save(record)
    return checkpoint


class InMemorySagaStore(SagaStore):
    """In-memory saga store for testing and single-node deployments."""

    def __init__(self) -> None:
        self._records: dict[str, SagaRecord] = {}

    async def create(self, record: SagaRecord) -> bool:
        if record.saga_id in self._records:
            return False
        snapshot = deepcopy(record)
        now = datetime.now(UTC)
        snapshot.updated_at = now
        record.updated_at = now
        self._records[record.saga_id] = snapshot
        return True

    async def claim_pending(self, expected: SagaRecord) -> bool:
        """Claim one matching snapshot within this event loop; not durable."""
        if not _pristine_pending(expected):
            raise EventStoreError("Invalid pending saga snapshot")
        try:
            snapshot = deepcopy(expected)
            current = self._records.get(snapshot.saga_id)
            encoded = strict_json_dumps(snapshot.data)
            if (
                not _pristine_pending(current)
                or strict_json_dumps(current.data) != encoded
            ):
                return False
            if current != snapshot:
                return False
            running = deepcopy(current)
            running.status = SagaStatus.RUNNING
            running.updated_at = datetime.now(UTC)
            self._records[snapshot.saga_id] = running
            return True
        except Exception:  # noqa: BLE001 — custom copy/equality can contain sensitive data
            raise EventStoreError(
                "Could not claim pending saga; outcome unknown"
            ) from None

    async def save_checkpoint(self, expected: SagaRecord, updated: SagaRecord) -> bool:
        """Compare and save one checkpoint within this event loop; not durable."""
        try:
            prior, following = deepcopy(expected), deepcopy(updated)
            key = _checkpoint_pair(prior, following)
            current = self._records.get(prior.saga_id)
            if (
                current is None
                or current.status is not prior.status
                or current.completed_at is not None
                or _interrupted_snapshot_key(current) != key
            ):
                return False
            self._records[prior.saga_id] = following
            return True
        except Exception:  # noqa: BLE001 — input and copy errors may contain data
            raise EventStoreError(
                "Could not save saga checkpoint; outcome unknown"
            ) from None

    async def mark_interrupted_failed(self, expected: SagaRecord) -> bool:
        """Compare and abandon within this event loop; not durable."""
        try:
            snapshot = deepcopy(expected)
            key = _interrupted_snapshot_key(snapshot)
            current = self._records.get(snapshot.saga_id)
            if (
                current is None
                or current.status is not snapshot.status
                or _interrupted_snapshot_key(current) != key
            ):
                return False
            failed = deepcopy(current)
            now = datetime.now(UTC)
            failed.status = SagaStatus.FAILED
            failed.updated_at = now
            failed.completed_at = now
            self._records[snapshot.saga_id] = failed
            return True
        except Exception:  # noqa: BLE001 — errors may contain data or follow mutation
            raise EventStoreError("Could not abandon saga; outcome unknown") from None

    async def save(self, record: SagaRecord) -> None:
        snapshot = deepcopy(record)
        # Prepare the snapshot before changing either the caller or the store.
        now = datetime.now(UTC)
        snapshot.updated_at = now
        record.updated_at = now
        self._records[record.saga_id] = snapshot

    async def load(self, saga_id: str) -> SagaRecord | None:
        return deepcopy(self._records.get(saga_id))

    async def list_by_name(self, saga_name: str) -> list[SagaRecord]:
        return deepcopy([r for r in self._records.values() if r.saga_name == saga_name])

    async def delete(self, saga_id: str) -> bool:
        return self._records.pop(saga_id, None) is not None

    def clear(self) -> None:
        """Clear all records (for testing)."""
        self._records.clear()
