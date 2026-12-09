"""Reconcile an interrupted sequential action without executing effects."""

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
    reconcile_sequential_step_completed,
    saga_step,
)
from quadkit.events.sagas.sql import _dict_to_step, _step_to_dict
from quadkit.events.sagas.store import InMemorySagaStore, SagaStore

pytestmark = pytest.mark.asyncio
FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_effect_complete": True,
}


def running_record():
    now = datetime.now(UTC)
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.RUNNING,
        runner_kind="sequential",
        definition_version="v1",
        steps={
            "first": SagaStepRecord(
                "first", SagaStepStatus.COMPLETED, now, now, {"x": 1}, None, 1
            ),
            "second": SagaStepRecord("second", SagaStepStatus.RUNNING, now, attempts=2),
        },
    )


async def invoke(store, old, output=None, **kwargs):
    return await reconcile_sequential_step_completed(
        store,
        old,
        "second",
        {"ticket": [1]} if output is None else output,
        reconciliation_id="case-17",
        **(FLAGS | kwargs),
    )


async def test_reconcile_records_operator_evidence_without_invoking_effects():
    store = InMemorySagaStore()
    await store.create(running_record())
    old = await store.load("id")
    output = {"ticket": [1]}
    assert await invoke(store, old, output)
    output["ticket"].append(2)
    saved = await store.load("id")
    assert saved.status is SagaStatus.RUNNING
    assert saved.steps["first"] == old.steps["first"]
    assert saved.steps["second"].status is SagaStepStatus.COMPLETED
    assert saved.steps["second"].output == {"ticket": [1]}
    assert saved.steps["second"].reconciliation_id == "case-17"
    assert saved.steps["second"].attempts == 2
    assert saved.steps["second"].completed_at is not None
    assert saved.updated_at > old.updated_at
    assert old.steps["second"].status is SagaStepStatus.RUNNING
    assert not await invoke(store, old)


async def test_reconciled_step_can_be_recovered_and_compensated():
    store = InMemorySagaStore()
    await store.create(running_record())
    old = await store.load("id")
    assert await invoke(store, old)
    updated = await store.load("id")
    calls = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            calls.append("rerun first")
            return SagaStepResult.Ok()

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append("undo first")
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            calls.append("rerun second")
            return SagaStepResult.Ok()

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            calls.append(("undo second", deepcopy(ctx.step_results["second"])))
            return SagaStepResult.Ok()

        @saga_step("third", max_retries=0)
        async def e(self, ctx):
            calls.append(("third", deepcopy(ctx.step_results["second"])))
            return SagaStepResult.fail("failure")

    r = SagaManagerProtocol(store)
    r.register(Saga, version="v1")
    await r.recover_completed_prefix(
        updated,
        confirm_fenced=True,
        confirm_compatible=True,
        confirm_reconciled=True,
        confirm_context=True,
    )
    assert calls == [
        ("third", {"ticket": [1]}),
        ("undo second", {"ticket": [1]}),
        "undo first",
    ]
    final = await store.load("id")
    assert final.status is SagaStatus.COMPENSATED
    assert final.steps["second"].reconciliation_id == "case-17"
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("value", [False, 1, None])
async def test_attestations_are_exact_and_precede_store_io(flag, value):
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock()
    with pytest.raises(ValueError, match="confirmed"):
        await invoke(store, running_record(), **{flag: value})
    store.save_checkpoint.assert_not_awaited()


@pytest.mark.parametrize(
    "defect",
    [
        "terminal",
        "compensating",
        "graph",
        "saga_error",
        "completion",
        "empty",
        "wrong_name",
        "wrong_order",
        "prior_running",
        "prior_failed",
        "prior_no_completion",
        "target_complete",
        "target_error",
        "target_output",
        "target_label",
        "target_no_start",
        "target_no_attempt",
        "nonjson",
        "label_empty",
        "label_long",
        "label_bad",
        "id_invalid",
        "date_overflow",
    ],
)
async def test_invalid_reconciliation_refuses_before_store_io(defect):
    old = running_record()
    output = {"ticket": [1]}
    name, label = "second", "case-17"
    if defect == "terminal":
        old.status = SagaStatus.COMPLETED
    elif defect == "compensating":
        old.status = SagaStatus.COMPENSATING
    elif defect == "graph":
        old.runner_kind = "graph"
    elif defect == "saga_error":
        old.error = "failed"
    elif defect == "completion":
        old.completed_at = datetime.now(UTC)
    elif defect == "empty":
        old.steps.clear()
    elif defect == "wrong_name":
        name = "first"
    elif defect == "wrong_order":
        old.steps = {"second": old.steps["second"], "first": old.steps["first"]}
    elif defect == "prior_running":
        old.steps["first"].status = SagaStepStatus.RUNNING
    elif defect == "prior_failed":
        old.steps["first"].status = SagaStepStatus.FAILED
    elif defect == "prior_no_completion":
        old.steps["first"].completed_at = None
    elif defect == "target_complete":
        old.steps["second"].status = SagaStepStatus.COMPLETED
    elif defect == "target_error":
        old.steps["second"].error = "bad"
    elif defect == "target_output":
        old.steps["second"].output = {"x": 1}
    elif defect == "target_label":
        old.steps["second"].reconciliation_id = "old"
    elif defect == "target_no_start":
        old.steps["second"].started_at = None
    elif defect == "target_no_attempt":
        old.steps["second"].attempts = 0
    elif defect == "nonjson":
        output = {"x": float("nan")}
    elif defect == "label_empty":
        label = " "
    elif defect == "label_long":
        label = "a" * 129
    elif defect == "label_bad":
        label = "\ud800"
    elif defect == "id_invalid":
        old.saga_id = " "
    elif defect == "date_overflow":
        old.updated_at = datetime.max.replace(tzinfo=UTC)
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError, match="Invalid sequential step reconciliation"):
        await reconcile_sequential_step_completed(
            store, old, name, output, reconciliation_id=label, **FLAGS
        )
    store.save_checkpoint.assert_not_awaited()


async def test_one_of_concurrent_same_snapshot_reconciliations_wins():
    store = InMemorySagaStore()
    await store.create(running_record())
    old = await store.load("id")
    results = await asyncio.gather(*(invoke(store, old) for _ in range(8)))
    assert results.count(True) == 1
    assert results.count(False) == 7


@pytest.mark.parametrize("mode", ["raise", "invalid", "cancel", "swallow"])
async def test_unknown_acknowledgement_may_follow_commit(mode):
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
    await store.create(running_record())
    old = await store.load("id")
    task = asyncio.create_task(invoke(store, old))
    await asyncio.wait_for(entered.wait(), 2)
    if mode in ("cancel", "swallow"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    assert (await store.load("id")).steps["second"].reconciliation_id == "case-17"
    assert old.steps["second"].status is SagaStepStatus.RUNNING


async def test_unsupported_checkpoint_store_fails_closed():
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await invoke(SagaStore(), running_record())


async def test_legacy_step_encoding_preserved_and_marker_roundtrips():
    old = running_record().steps["first"]
    encoded = _step_to_dict(old)
    assert "reconciliation_id" not in encoded
    assert _dict_to_step(encoded) == old
    old.reconciliation_id = "case-17"
    encoded = _step_to_dict(old)
    assert encoded["reconciliation_id"] == "case-17"
    assert _dict_to_step(encoded) == old


async def test_reconciliation_marker_participates_in_snapshot_comparison():
    store = InMemorySagaStore()
    await store.create(running_record())
    old = await store.load("id")
    changed = deepcopy(old)
    changed.steps["first"].reconciliation_id = "other"
    store._records["id"] = changed
    assert not await invoke(store, old)
    assert (await store.load("id")).steps["first"].reconciliation_id == "other"


@pytest.mark.parametrize("bad", [True, 1, "", " ", "a" * 129, "\ud800"])
async def test_invalid_persisted_reconciliation_marker_rejected(bad):
    step = running_record().steps["first"]
    encoded = _step_to_dict(step)
    encoded["reconciliation_id"] = bad
    with pytest.raises(ValueError, match="Invalid saga step"):
        _dict_to_step(encoded)
    step.reconciliation_id = bad
    store = InMemorySagaStore()
    old = running_record()
    old.steps["first"] = step
    with pytest.raises(EventStoreError, match="Invalid sequential step"):
        await invoke(store, old)


async def test_legacy_unknown_provenance_requires_attestations_not_guarantees():
    store = InMemorySagaStore()
    record = running_record()
    record.runner_kind = None
    record.definition_version = None
    await store.create(record)
    old = await store.load("id")
    assert await invoke(store, old)
    saved = await store.load("id")
    assert saved.runner_kind is None
    assert saved.definition_version is None
    assert saved.steps["second"].reconciliation_id == "case-17"


async def test_reconciliation_detaches_output_and_snapshot_before_io():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    store = Paused()
    await store.create(running_record())
    old = await store.load("id")
    output = {"ticket": [1]}
    task = asyncio.create_task(invoke(store, old, output))
    await asyncio.wait_for(entered.wait(), 2)
    old.steps["first"].output["x"] = 99
    output["ticket"].append(99)
    release.set()
    assert await task
    saved = await store.load("id")
    assert saved.steps["first"].output == {"x": 1}
    assert saved.steps["second"].output == {"ticket": [1]}


async def test_false_fencing_does_not_stop_an_inflight_action_after_reconciliation():
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            entered.set()
            await release.wait()
            effects.append("late first effect")
            return SagaStepResult.Ok({"ticket": 17})

        @saga_step("second", max_retries=0)
        async def b(self, ctx):
            effects.append("second effect")
            return SagaStepResult.Ok()

    store = InMemorySagaStore()
    original = SagaManagerProtocol(store)
    original.register(Saga, version="v1")
    saga_id = await original.start("s")
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    observed = await store.load(saga_id)
    # Deliberately false confirmations: the first action is still in flight.
    assert await reconcile_sequential_step_completed(
        store, observed, "first", {"ticket": 17}, reconciliation_id="case-17", **FLAGS
    )
    recovered = SagaManagerProtocol(store)
    recovered.register(Saga, version="v1")
    marked = await store.load(saga_id)
    await recovered.recover_completed_prefix(
        marked,
        confirm_fenced=True,
        confirm_compatible=True,
        confirm_reconciled=True,
        confirm_context=True,
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert effects == ["second effect", "late first effect"]
    assert (await store.load(saga_id)).status is SagaStatus.COMPLETED
    await original.close()
    await recovered.close()
