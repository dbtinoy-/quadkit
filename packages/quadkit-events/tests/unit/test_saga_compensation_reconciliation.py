"""Attest interrupted compensation outcomes without invoking any effects."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepResult,
    SagaStepStatus,
    reconcile_sequential_compensation,
    saga_step,
)
from quadkit.events.sagas.sql import _dict_to_step, _step_to_dict
from quadkit.events.sagas.store import InMemorySagaStore, SagaStore

pytestmark = pytest.mark.asyncio
FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_outcome_verified": True,
}
RECOVER = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_context": True,
}


def record():
    now = datetime.now(UTC)
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.COMPENSATING,
        runner_kind="sequential",
        definition_version="v1",
        error="failed action",
        steps={
            "first": SagaStepRecord(
                "first", SagaStepStatus.COMPLETED, now, now, {"first": 1}, None, 1
            ),
            "second": SagaStepRecord(
                "second",
                SagaStepStatus.COMPENSATING,
                now,
                now,
                {"second": 2},
                None,
                2,
                "action-case",
            ),
            "third": SagaStepRecord(
                "third", SagaStepStatus.COMPENSATED, now, now, {"third": 3}, None, 1
            ),
            "fourth": SagaStepRecord(
                "fourth", SagaStepStatus.FAILED, now, now, {}, "failed action", 1
            ),
        },
    )


async def decide(store, old, *, succeeded=True, **kwargs):
    return await reconcile_sequential_compensation(
        store,
        old,
        "second",
        succeeded=succeeded,
        reconciliation_id="comp-case",
        **(FLAGS | kwargs),
    )


def saga(calls):
    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            calls.append("action first")
            return SagaStepResult.Ok()

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append(("undo first", deepcopy(ctx.step_results)))
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            calls.append("action second")
            return SagaStepResult.Ok()

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            calls.append("undo second")
            return SagaStepResult.Ok()

        @saga_step("third", max_retries=0)
        async def e(self, ctx):
            calls.append("action third")
            return SagaStepResult.Ok()

        @saga_step("third", compensation=True)
        async def f(self, ctx):
            calls.append("undo third")
            return SagaStepResult.Ok()

        @saga_step("fourth", max_retries=0)
        async def g(self, ctx):
            calls.append("action fourth")
            return SagaStepResult.fail("failed action")

    return Saga


@pytest.mark.parametrize("succeeded", [True, False])
async def test_reconcile_then_resume_preserves_distinct_labels_and_outcome(succeeded):
    store = InMemorySagaStore()
    await store.create(record())
    old = await store.load("id")
    assert await decide(store, old, succeeded=succeeded)
    marked = await store.load("id")
    target = marked.steps["second"]
    assert target.status is (
        SagaStepStatus.COMPENSATED if succeeded else SagaStepStatus.FAILED
    )
    assert target.error == (None if succeeded else "Saga compensation failed")
    assert target.reconciliation_id == "action-case"
    assert target.compensation_reconciliation_id == "comp-case"
    assert target.started_at == old.steps["second"].started_at
    assert target.completed_at == old.steps["second"].completed_at
    assert target.output == old.steps["second"].output
    assert marked.error == "failed action"
    assert old.steps["second"].status is SagaStepStatus.COMPENSATING
    assert not await decide(store, old, succeeded=succeeded)
    calls = []
    runner = SagaManagerProtocol(store)
    runner.register(saga(calls), version="v1")
    await runner.recover_compensation_boundary(marked, **RECOVER)
    assert calls == [
        (
            "undo first",
            {"first": {"first": 1}, "second": {"second": 2}, "third": {"third": 3}},
        )
    ]
    final = await store.load("id")
    assert final.status is (SagaStatus.COMPENSATED if succeeded else SagaStatus.FAILED)
    assert final.steps["second"].reconciliation_id == "action-case"
    assert final.steps["second"].compensation_reconciliation_id == "comp-case"
    await runner.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, None, 1])
async def test_exact_confirmation_required_before_io(flag, bad):
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock()
    with pytest.raises(ValueError, match="confirmed"):
        await decide(store, record(), **{flag: bad})
    store.save_checkpoint.assert_not_awaited()


@pytest.mark.parametrize("bad", [None, 0, 1, "true"])
async def test_outcome_must_be_exact_boolean(bad):
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError, match="Invalid sequential compensation"):
        await decide(store, record(), succeeded=bad)
    store.save_checkpoint.assert_not_awaited()


@pytest.mark.parametrize(
    "defect",
    [
        "status",
        "graph",
        "empty",
        "no_target",
        "target_last",
        "target_completed",
        "target_running",
        "target_error",
        "target_label",
        "target_no_start",
        "target_no_finish",
        "target_no_attempt",
        "prior_compensating",
        "prior_compensated",
        "prior_marker",
        "suffix_completed",
        "suffix_compensating",
        "suffix_failed_error",
        "suffix_compensated_error",
        "failed_error_mismatch",
        "failed_output",
        "failed_marker",
        "failed_action_marker",
        "invalid_data",
        "bad_label",
        "overflow",
    ],
)
async def test_refuses_ambiguous_or_invalid_states_before_io(defect):
    old = record()
    name, label = "second", "comp-case"
    if defect == "status":
        old.status = SagaStatus.RUNNING
    elif defect == "graph":
        old.runner_kind = "graph"
    elif defect == "empty":
        old.steps.clear()
    elif defect == "no_target":
        name = "missing"
    elif defect == "target_last":
        name = "fourth"
    elif defect == "target_completed":
        old.steps["second"].status = SagaStepStatus.COMPLETED
    elif defect == "target_running":
        old.steps["second"].status = SagaStepStatus.RUNNING
    elif defect == "target_error":
        old.steps["second"].error = "bad"
    elif defect == "target_label":
        old.steps["second"].compensation_reconciliation_id = "old"
    elif defect == "target_no_start":
        old.steps["second"].started_at = None
    elif defect == "target_no_finish":
        old.steps["second"].completed_at = None
    elif defect == "target_no_attempt":
        old.steps["second"].attempts = 0
    elif defect == "prior_compensating":
        old.steps["first"].status = SagaStepStatus.COMPENSATING
    elif defect == "prior_compensated":
        old.steps["first"].status = SagaStepStatus.COMPENSATED
    elif defect == "prior_marker":
        old.steps["first"].compensation_reconciliation_id = "bad"
    elif defect == "suffix_completed":
        old.steps["third"].status = SagaStepStatus.COMPLETED
    elif defect == "suffix_compensating":
        old.steps["third"].status = SagaStepStatus.COMPENSATING
    elif defect == "suffix_failed_error":
        old.steps["third"].status = SagaStepStatus.FAILED
        old.steps["third"].error = "wrong"
    elif defect == "suffix_compensated_error":
        old.steps["third"].error = "wrong"
    elif defect == "failed_error_mismatch":
        old.error = "other"
    elif defect == "failed_output":
        old.steps["fourth"].output = {"x": 1}
    elif defect == "failed_marker":
        old.steps["fourth"].compensation_reconciliation_id = "wrong"
    elif defect == "failed_action_marker":
        old.steps["fourth"].reconciliation_id = "wrong"
    elif defect == "invalid_data":
        old.data = {"x": float("nan")}
    elif defect == "bad_label":
        label = "\ud800"
    elif defect == "overflow":
        old.updated_at = datetime.max.replace(tzinfo=UTC)
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError, match="Invalid sequential compensation"):
        await reconcile_sequential_compensation(
            store, old, name, succeeded=True, reconciliation_id=label, **FLAGS
        )
    store.save_checkpoint.assert_not_awaited()


async def test_concurrent_same_snapshot_and_changed_marker_are_compared():
    store = InMemorySagaStore()
    await store.create(record())
    old = await store.load("id")
    outcomes = await asyncio.gather(*(decide(store, old) for _ in range(8)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 7
    other = InMemorySagaStore()
    await other.create(record())
    prior = await other.load("id")
    changed = deepcopy(prior)
    changed.steps["third"].compensation_reconciliation_id = "different"
    other._records["id"] = changed
    assert not await decide(other, prior)
    assert (await other.load("id")).steps[
        "third"
    ].compensation_reconciliation_id == "different"


@pytest.mark.parametrize("mode", ["raise", "invalid", "cancel", "swallow"])
async def test_lost_invalid_and_cancelled_ack_can_follow_commit(mode):
    entered = asyncio.Event()

    class Lost(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            entered.set()
            if mode in ("cancel", "swallow"):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if mode == "cancel":
                        raise
            if mode == "raise":
                raise OSError("private")
            return 1 if mode == "invalid" else True

    store = Lost()
    await store.create(record())
    old = await store.load("id")
    task = asyncio.create_task(decide(store, old))
    await asyncio.wait_for(entered.wait(), 2)
    if mode in ("cancel", "swallow"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await store.load("id")
    assert saved.steps["second"].compensation_reconciliation_id == "comp-case"
    assert old.steps["second"].status is SagaStepStatus.COMPENSATING


async def test_unimplemented_checkpoint_fails_closed():
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await decide(SagaStore(), record())


async def test_legacy_encoding_and_both_labels_roundtrip():
    step = record().steps["second"]
    encoded = _step_to_dict(step)
    assert encoded["reconciliation_id"] == "action-case"
    assert "compensation_reconciliation_id" not in encoded
    assert _dict_to_step(encoded) == step
    step.compensation_reconciliation_id = "comp-case"
    encoded = _step_to_dict(step)
    assert encoded["compensation_reconciliation_id"] == "comp-case"
    assert _dict_to_step(encoded) == step


@pytest.mark.parametrize("bad", [True, 1, "", " ", "a" * 129, "\ud800"])
async def test_malformed_persisted_compensation_label_rejected(bad):
    old = record()
    old.steps["third"].compensation_reconciliation_id = bad
    encoded = _step_to_dict(old.steps["third"])
    with pytest.raises(ValueError, match="Invalid saga step"):
        _dict_to_step(encoded)
    store = InMemorySagaStore()
    with pytest.raises(EventStoreError, match="Invalid sequential compensation"):
        await decide(store, old)


async def test_false_fencing_allows_inflight_compensation_effect_after_recovery():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            return SagaStepResult.Ok()

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append("undo first")
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            return SagaStepResult.Ok()

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            entered.set()
            await release.wait()
            calls.append("late undo second")
            return SagaStepResult.Ok()

        @saga_step("third", max_retries=0)
        async def e(self, ctx):
            return SagaStepResult.fail("fail")

    store = InMemorySagaStore()
    original = SagaManagerProtocol(store)
    original.register(Saga, version="v1")
    saga_id = await original.start("s")
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    observed = await store.load(saga_id)
    # Deliberately false attestations: the prior compensation is still running.
    assert await reconcile_sequential_compensation(
        store, observed, "second", succeeded=True, reconciliation_id="case", **FLAGS
    )
    recovered = SagaManagerProtocol(store)
    recovered.register(Saga, version="v1")
    await recovered.recover_compensation_boundary(await store.load(saga_id), **RECOVER)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert calls == ["undo first", "late undo second"]
    assert (await store.load(saga_id)).status is SagaStatus.COMPENSATED
    await original.close()
    await recovered.close()


async def test_reconciliation_snapshot_is_detached_before_await():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    store = Paused()
    await store.create(record())
    old = await store.load("id")
    task = asyncio.create_task(decide(store, old))
    await asyncio.wait_for(entered.wait(), 2)
    old.steps["second"].output["second"] = 999
    old.steps["third"].status = SagaStepStatus.FAILED
    release.set()
    assert await task
    saved = await store.load("id")
    assert saved.steps["second"].output == {"second": 2}
    assert saved.steps["third"].status is SagaStepStatus.COMPENSATED


async def test_unknown_legacy_provenance_remains_unknown():
    store = InMemorySagaStore()
    old = record()
    old.runner_kind = None
    old.definition_version = None
    await store.create(old)
    assert await decide(store, await store.load("id"))
    saved = await store.load("id")
    assert saved.runner_kind is None
    assert saved.definition_version is None


async def test_completed_prefix_recovery_refuses_compensation_label_on_completed_step():
    store = InMemorySagaStore()
    now = datetime.now(UTC)
    old = SagaRecord(
        "id",
        "s",
        status=SagaStatus.RUNNING,
        runner_kind="sequential",
        definition_version="v1",
        steps={
            "first": SagaStepRecord(
                "first",
                SagaStepStatus.COMPLETED,
                now,
                now,
                {},
                None,
                1,
                compensation_reconciliation_id="case",
            )
        },
    )
    await store.create(old)
    calls = []
    runner = SagaManagerProtocol(store)
    runner.register(saga(calls), version="v1")
    with pytest.raises(EventStoreError, match="Invalid completed-prefix"):
        await runner.recover_completed_prefix(await store.load("id"), **RECOVER)
    assert not calls
    await runner.close()
