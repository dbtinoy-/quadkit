"""Operator-directed recovery at sequential compensation boundaries."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaContext,
    SagaManagerProtocol,
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepResult,
    SagaStepStatus,
    saga_step,
)
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio
FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_context": True,
}


def record(
    statuses=(SagaStepStatus.COMPLETED, SagaStepStatus.COMPENSATED),
    error="action failed",
):
    now = datetime.now(UTC)
    states = {}
    for name, status in zip(("first", "second"), statuses, strict=False):
        states[name] = SagaStepRecord(
            name,
            status,
            now,
            now,
            {"result": name},
            "Saga compensation failed" if status is SagaStepStatus.FAILED else None,
            1,
        )
    states["third"] = SagaStepRecord(
        "third", SagaStepStatus.FAILED, now, now, {}, error, 1
    )
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.COMPENSATING,
        runner_kind="sequential",
        definition_version="v1",
        data={"order": 7},
        error=error,
        steps=states,
    )


def saga(calls, *, fail_undo=False, wait=None):
    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            calls.append("action first")
            return SagaStepResult.Ok()

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append(
                (
                    "undo first",
                    deepcopy(ctx.data),
                    deepcopy(ctx.step_results),
                    deepcopy(ctx.metadata),
                )
            )
            if wait:
                wait[0].set()
                await wait[1].wait()
            return SagaStepResult.fail("failed") if fail_undo else SagaStepResult.Ok()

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
            return SagaStepResult.fail("action failed")

    return Saga


async def setup(store, calls, rec=None, **kwargs):
    assert await store.create(rec or record())
    old = await store.load("id")
    r = SagaManagerProtocol(store)
    r.register(saga(calls, **kwargs), version="v1")
    return r, old


@pytest.mark.parametrize(
    ("prior", "fail_undo", "expected"),
    [
        (SagaStepStatus.COMPENSATED, False, SagaStatus.COMPENSATED),
        (SagaStepStatus.FAILED, False, SagaStatus.FAILED),
        (SagaStepStatus.COMPENSATED, True, SagaStatus.FAILED),
    ],
)
async def test_resumes_only_pending_compensation_and_preserves_prior_failure(
    prior, fail_undo, expected
):
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(
        store, calls, record((SagaStepStatus.COMPLETED, prior)), fail_undo=fail_undo
    )
    await r.recover_compensation_boundary(old, **FLAGS)
    assert calls == [
        (
            "undo first",
            {"order": 7},
            {"first": {"result": "first"}, "second": {"result": "second"}},
            {},
        )
    ]
    saved = await store.load("id")
    assert saved.status is expected
    assert saved.steps["second"].status is prior
    assert saved.steps["first"].status is (
        SagaStepStatus.FAILED if fail_undo else SagaStepStatus.COMPENSATED
    )
    assert saved.error == "action failed"
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_compensation_boundary(old, **FLAGS)
    await r.close()


async def test_unstarted_compensations_execute_in_reverse_order():
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(
        store, calls, record((SagaStepStatus.COMPLETED, SagaStepStatus.COMPLETED))
    )
    await r.recover_compensation_boundary(old, **FLAGS)
    assert calls[0] == "undo second"
    assert calls[1][0] == "undo first"
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


async def test_no_remaining_compensation_finalizes_preserving_failure():
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(
        store, calls, record((SagaStepStatus.FAILED, SagaStepStatus.COMPENSATED))
    )
    await r.recover_compensation_boundary(old, **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.FAILED
    await r.close()


async def test_operator_reconstructed_context_is_used_without_being_persisted():
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(store, calls)
    context = SagaContext("id", "s", {"value": [1]}, {"custom": {"x": 2}}, {"key": "v"})
    await r.recover_compensation_boundary(old, reconstructed_context=context, **FLAGS)
    assert calls == [("undo first", {"value": [1]}, {"custom": {"x": 2}}, {"key": "v"})]
    saved = await store.load("id")
    assert saved.data == old.data
    assert saved.steps["first"].output == old.steps["first"].output
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [None, False, 1])
async def test_exact_attestations_required(flag, bad):
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(store, calls)
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    with pytest.raises(ValueError, match="confirmed"):
        await r.recover_compensation_boundary(old, **(FLAGS | {flag: bad}))
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


@pytest.mark.parametrize(
    "defect",
    [
        "running",
        "terminal",
        "empty",
        "wrong_failure",
        "different_error",
        "failed_output",
        "failed_label",
        "no_attempt",
        "no_start",
        "no_end",
        "in_flight",
        "prior_running",
        "out_of_order",
        "prior_failed_error",
        "prior_completed_error",
        "prior_compensated_error",
        "wrong_kind",
        "wrong_version",
        "invalid_json",
        "bad_context",
        "no_factory",
    ],
)
async def test_invalid_snapshot_or_context_rejected_before_io(defect):
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(store, calls)
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    if defect == "running":
        old.status = SagaStatus.RUNNING
    elif defect == "terminal":
        old.status = SagaStatus.FAILED
    elif defect == "empty":
        old.steps.clear()
    elif defect == "wrong_failure":
        old.steps["third"].status = SagaStepStatus.COMPLETED
    elif defect == "different_error":
        old.error = "other"
    elif defect == "failed_output":
        old.steps["third"].output = {"x": 1}
    elif defect == "failed_label":
        old.steps["third"].reconciliation_id = "case"
    elif defect == "no_attempt":
        old.steps["first"].attempts = 0
    elif defect == "no_start":
        old.steps["first"].started_at = None
    elif defect == "no_end":
        old.steps["third"].completed_at = None
    elif defect == "in_flight":
        old.steps["first"].status = SagaStepStatus.COMPENSATING
    elif defect == "prior_running":
        old.steps["first"].status = SagaStepStatus.RUNNING
    elif defect == "out_of_order":
        old.steps["first"].status = SagaStepStatus.COMPENSATED
        old.steps["second"].status = SagaStepStatus.COMPLETED
    elif defect == "prior_failed_error":
        old.steps["first"].status = SagaStepStatus.FAILED
        old.steps["first"].error = "wrong"
    elif defect == "prior_completed_error":
        old.steps["first"].error = "wrong"
    elif defect == "prior_compensated_error":
        old.steps["second"].error = "wrong"
    elif defect == "wrong_kind":
        old.runner_kind = "graph"
    elif defect == "wrong_version":
        old.definition_version = "v2"
    elif defect == "invalid_json":
        old.steps["first"].output["bad"] = float("nan")
    elif defect == "no_factory":
        r._factories.clear()
    context = SagaContext("wrong", "s") if defect == "bad_context" else None
    with pytest.raises(EventStoreError):
        await r.recover_compensation_boundary(
            old, reconstructed_context=context, **FLAGS
        )
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


@pytest.mark.parametrize("mutation", ["names", "order", "factory"])
async def test_plan_mismatch_or_setup_failure_stops_without_compensations(mutation):
    store = InMemorySagaStore()
    calls = []
    rec = record()
    if mutation == "names":
        first = rec.steps["first"]
        first.step_name = "other"
        rec.steps = {
            "other": first,
            "second": rec.steps["second"],
            "third": rec.steps["third"],
        }
    elif mutation == "order":
        rec.steps["second"].status = SagaStepStatus.COMPLETED
        rec.steps["first"].status = SagaStepStatus.COMPENSATED
        rec.steps = {
            "second": rec.steps["second"],
            "first": rec.steps["first"],
            "third": rec.steps["third"],
        }
    r, old = await setup(store, calls, rec)
    if mutation == "factory":

        class Bad(SagaBase):
            name = "s"

            def __init__(self):
                raise ValueError("private")

        r.register(Bad, version="v1")
    with pytest.raises(EventStoreError):
        await r.recover_compensation_boundary(old, **FLAGS)
    saved = await store.load("id")
    assert saved.status is SagaStatus.COMPENSATING
    assert saved.updated_at > old.updated_at
    assert not calls
    await r.close()


@pytest.mark.parametrize("mode", ["raise", "invalid", "cancel"])
async def test_lost_initial_ack_prevents_setup_and_compensation(mode):
    entered = asyncio.Event()

    class Lost(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            entered.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            if mode == "raise":
                raise OSError("private")
            return 1

    store = Lost()
    calls = []
    r, old = await setup(store, calls)
    task = asyncio.create_task(r.recover_compensation_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    assert not calls
    saved = await store.load("id")
    assert saved.status is SagaStatus.COMPENSATING
    assert saved.steps == old.steps
    assert saved.updated_at > old.updated_at
    await r.close()


async def test_cancellation_during_compensation_leaves_intent_and_refuses_recovery():
    store = InMemorySagaStore()
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    r, old = await setup(store, calls, wait=(entered, release))
    task = asyncio.create_task(r.recover_compensation_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = await store.load("id")
    assert saved.steps["first"].status is SagaStepStatus.COMPENSATING
    with pytest.raises(EventStoreError, match="Invalid compensation boundary"):
        await r.recover_compensation_boundary(saved, **FLAGS)
    await r.close()


async def test_same_snapshot_competing_recoveries_and_local_close():
    store = InMemorySagaStore()
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    first, old = await setup(store, calls, wait=(entered, release))
    second = SagaManagerProtocol(store)
    second.register(saga(calls), version="v1")
    task = asyncio.create_task(first.recover_compensation_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await first.recover_compensation_boundary(old, **FLAGS)
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await second.recover_compensation_boundary(old, **FLAGS)
    closing = asyncio.create_task(first.close(cancel=True))
    await asyncio.sleep(0)
    assert not task.done()
    assert not closing.done()
    release.set()
    await task
    await closing
    await second.close()
    assert len(calls) == 1


async def test_snapshot_context_and_factory_are_pinned_before_checkpoint():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        pause = True

        async def save_checkpoint(self, expected, updated):
            if self.pause:
                self.pause = False
                entered.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    store = Paused()
    calls, other = [], []
    r, old = await setup(store, calls)
    context = SagaContext("id", "s", {"x": [1]}, {"r": [2]}, {"m": [3]})
    task = asyncio.create_task(
        r.recover_compensation_boundary(old, reconstructed_context=context, **FLAGS)
    )
    await asyncio.wait_for(entered.wait(), 2)
    old.data["order"] = 99
    context.data["x"].append(99)
    context.step_results["r"].append(99)
    context.metadata["m"].append(99)
    r.register(saga(other), version="v1")
    release.set()
    await task
    assert calls == [("undo first", {"x": [1]}, {"r": [2]}, {"m": [3]})]
    assert not other
    await r.close()


async def test_first_action_failed_and_no_compensations_finishes_vacuously():
    now = datetime.now(UTC)
    failed = SagaStepRecord("first", SagaStepStatus.FAILED, now, now, {}, "failure", 1)
    rec = SagaRecord(
        "id",
        "s",
        status=SagaStatus.COMPENSATING,
        error="failure",
        steps={"first": failed},
        runner_kind="sequential",
        definition_version="v1",
    )
    store = InMemorySagaStore()
    calls = []
    r, old = await setup(store, calls, rec)
    await r.recover_compensation_boundary(old, **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


async def test_abandonment_invalidates_stale_boundary_before_setup():
    from quadkit.events.sagas import abandon_interrupted

    store = InMemorySagaStore()
    calls = []
    r, old = await setup(store, calls)
    assert await abandon_interrupted(
        store, old, confirm_fenced=True, confirm_reconciled=True
    )
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_compensation_boundary(old, **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.FAILED
    await r.close()


async def test_legacy_unversioned_record_preserves_unknown_provenance():
    store = InMemorySagaStore()
    calls = []
    rec = record()
    rec.runner_kind = None
    rec.definition_version = None
    r, old = await setup(store, calls, rec)
    await r.recover_compensation_boundary(old, **FLAGS)
    saved = await store.load("id")
    assert saved.runner_kind is None
    assert saved.definition_version is None
    assert saved.status is SagaStatus.COMPENSATED
    await r.close()
