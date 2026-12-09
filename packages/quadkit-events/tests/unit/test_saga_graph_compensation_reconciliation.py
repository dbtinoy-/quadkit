"""Operator-attested outcomes for in-flight graph compensation."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepResult,
    SagaStepStatus,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore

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


class Action:
    def __init__(self, name, calls, *, wait=None):
        self.name, self.calls, self.wait = name, calls, wait

    async def execute(self, ctx):
        self.calls.append(("action", self.name))
        return (
            SagaStepResult.fail("forward failure")
            if self.name == "end"
            else SagaStepResult.Ok({"v": self.name})
        )

    async def compensate(self, ctx):
        if self.wait:
            self.wait[0].set()
            await self.wait[1].wait()
        self.calls.append(("undo", self.name, deepcopy(ctx.step_results)))
        return SagaStepResult.Ok()


def runner(store, calls, wait=None):
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep("first", Action("first", calls), next_step="target"),
            OrchestratedStep(
                "target", Action("target", calls, wait=wait), next_step="end"
            ),
            OrchestratedStep("end", Action("end", calls)),
        ],
        version="v1",
    )
    return r


def record():
    now = datetime.now(UTC)
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.COMPENSATING,
        runner_kind="graph",
        definition_version="v1",
        error="forward failure",
        steps={
            "first": SagaStepRecord(
                "first", SagaStepStatus.COMPLETED, now, now, {"v": 1}, None, 1
            ),
            "target": SagaStepRecord(
                "target",
                SagaStepStatus.COMPENSATING,
                now,
                now,
                {"v": 2},
                "action warning",
                1,
                reconciliation_id="action-case",
            ),
            "end": SagaStepRecord(
                "end", SagaStepStatus.FAILED, now, now, {}, "forward failure", 1
            ),
        },
    )


async def invoke(
    r, old, *, succeeded=True, name="target", label="undo-case", flags=None
):
    return await r.reconcile_leaf_compensation(
        old,
        name,
        succeeded=succeeded,
        reconciliation_id=label,
        **(FLAGS if flags is None else flags),
    )


@pytest.mark.parametrize("succeeded", [False, True])
async def test_reconciliation_preserves_action_and_recovery_respects_outcome(succeeded):
    store, calls = InMemorySagaStore(), []
    await store.create(record())
    old = await store.load("id")
    r = runner(store, calls)
    assert await invoke(r, old, succeeded=succeeded)
    marked = await store.load("id")
    step = marked.steps["target"]
    assert step.status is (
        SagaStepStatus.COMPENSATED if succeeded else SagaStepStatus.FAILED
    )
    assert step.output == old.steps["target"].output
    assert step.completed_at == old.steps["target"].completed_at
    assert step.attempts == 1
    assert step.error == ("action warning" if succeeded else "Saga compensation failed")
    assert step.reconciliation_id == "action-case"
    assert step.compensation_reconciliation_id == "undo-case"
    assert marked.status is SagaStatus.COMPENSATING
    assert not calls
    assert not await invoke(r, old, succeeded=succeeded)
    await r.recover_compensation_boundary(marked, **RECOVER)
    final = await store.load("id")
    assert final.status is (SagaStatus.COMPENSATED if succeeded else SagaStatus.FAILED)
    assert final.steps["target"].compensation_reconciliation_id == "undo-case"
    assert calls == [("undo", "first", {"first": {"v": 1}, "target": {"v": 2}})]
    await r.close()


async def test_reconciled_failure_finalizes_even_with_no_pending_compensations():
    old = record()
    old.steps["first"].status = SagaStepStatus.COMPENSATED
    old.steps["target"].status = SagaStepStatus.FAILED
    old.steps["target"].error = "Saga compensation failed"
    old.steps["target"].compensation_reconciliation_id = "case"
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls)
    await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    assert (await store.load("id")).status is SagaStatus.FAILED
    assert not calls
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, None, 1])
async def test_exact_attestations_before_io(flag, bad):
    store, calls = InMemorySagaStore(), []
    store.save_checkpoint = AsyncMock()
    r = runner(store, calls)
    with pytest.raises(ValueError, match="confirmed"):
        await invoke(r, record(), flags=FLAGS | {flag: bad})
    store.save_checkpoint.assert_not_awaited()
    await r.close()


@pytest.mark.parametrize(
    "defect",
    [
        "running",
        "terminal",
        "empty",
        "not_target",
        "target_final",
        "target_done",
        "target_label",
        "no_start",
        "no_end",
        "attempts",
        "first_running",
        "first_compensating",
        "first_compensated",
        "first_failed",
        "wrong_order",
        "wrong_final",
        "wrong_error",
        "final_comp_label",
        "bad_kind",
        "bad_version",
        "bad_label",
        "bad_success",
        "invalid_output",
        "date_overflow",
        "missing_plan",
        "parallel",
        "routed_failure",
    ],
)
async def test_invalid_inputs_and_ambiguous_routes_fail_before_io(defect):
    old = record()
    store, calls = InMemorySagaStore(), []
    store.save_checkpoint = AsyncMock()
    r = runner(store, calls)
    kw = {}
    if defect == "running":
        old.status = SagaStatus.RUNNING
    elif defect == "terminal":
        old.status = SagaStatus.FAILED
    elif defect == "empty":
        old.steps.clear()
    elif defect == "not_target":
        kw["name"] = "missing"
    elif defect == "target_final":
        kw["name"] = "end"
    elif defect == "target_done":
        old.steps["target"].status = SagaStepStatus.COMPENSATED
    elif defect == "target_label":
        old.steps["target"].compensation_reconciliation_id = "previous"
    elif defect == "no_start":
        old.steps["target"].started_at = None
    elif defect == "no_end":
        old.steps["target"].completed_at = None
    elif defect == "attempts":
        old.steps["target"].attempts = 2
    elif defect == "first_running":
        old.steps["first"].status = SagaStepStatus.RUNNING
    elif defect == "first_compensating":
        old.steps["first"].status = SagaStepStatus.COMPENSATING
    elif defect == "first_compensated":
        old.steps["first"].status = SagaStepStatus.COMPENSATED
    elif defect == "first_failed":
        old.steps["first"].status = SagaStepStatus.FAILED
    elif defect == "wrong_order":
        old.steps = {
            "target": old.steps["target"],
            "first": old.steps["first"],
            "end": old.steps["end"],
        }
    elif defect == "wrong_final":
        old.steps["end"].status = SagaStepStatus.COMPLETED
    elif defect == "wrong_error":
        old.error = "different"
    elif defect == "final_comp_label":
        old.steps["end"].compensation_reconciliation_id = "bad"
    elif defect == "bad_kind":
        old.runner_kind = "sequential"
    elif defect == "bad_version":
        old.definition_version = "wrong"
    elif defect == "bad_label":
        kw["label"] = "\ud800"
    elif defect == "bad_success":
        kw["succeeded"] = 1
    elif defect == "invalid_output":
        old.steps["target"].output["x"] = float("nan")
    elif defect == "date_overflow":
        old.updated_at = datetime.max.replace(tzinfo=UTC)
    elif defect == "missing_plan":
        r._definitions.clear()
    elif defect == "parallel":
        r.define(
            "s",
            [
                OrchestratedStep("first", Action("first", calls), next_step="target"),
                OrchestratedStep(
                    "target",
                    Action("target", calls),
                    next_step="end",
                    parallel=[OrchestratedStep("child", Action("child", calls))],
                ),
                OrchestratedStep("end", Action("end", calls)),
            ],
            version="v1",
        )
    elif defect == "routed_failure":
        r.define(
            "s",
            [
                OrchestratedStep("first", Action("first", calls), next_step="target"),
                OrchestratedStep("target", Action("target", calls), next_step="end"),
                OrchestratedStep("end", Action("end", calls), on_failure="other"),
                OrchestratedStep("other", Action("other", calls)),
            ],
            version="v1",
        )
    with pytest.raises(EventStoreError):
        await invoke(r, old, **kw)
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


async def test_prior_labelled_failure_is_preserved_across_another_reconciliation():
    old = record()
    old.steps["first"].status = SagaStepStatus.COMPENSATING
    old.steps["target"].status = SagaStepStatus.FAILED
    old.steps["target"].error = "Saga compensation failed"
    old.steps["target"].compensation_reconciliation_id = "earlier-failure"
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls)
    assert await invoke(r, await store.load("id"), name="first")
    await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    saved = await store.load("id")
    assert saved.status is SagaStatus.FAILED
    assert saved.steps["target"].compensation_reconciliation_id == "earlier-failure"
    assert saved.steps["first"].compensation_reconciliation_id == "undo-case"
    assert saved.steps["first"].completed_at == old.steps["first"].completed_at
    assert not calls
    await r.close()


async def test_detachment_and_pinned_plan_before_io():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    store, calls = Paused(), []
    await store.create(record())
    old = await store.load("id")
    r = runner(store, calls)
    task = asyncio.create_task(invoke(r, old))
    await asyncio.wait_for(entered.wait(), 2)
    old.steps.clear()
    r.define("s", [OrchestratedStep("wrong", Action("wrong", calls))])
    release.set()
    assert await task
    assert (await store.load("id")).steps["target"].output == {"v": 2}
    assert not calls
    await r.close()


@pytest.mark.parametrize("mode", ["raise", "invalid", "cancel", "swallow"])
async def test_ambiguous_checkpoint_acknowledgement(mode):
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

    store, calls = Lost(), []
    await store.create(record())
    r = runner(store, calls)
    task = asyncio.create_task(invoke(r, await store.load("id")))
    await asyncio.wait_for(entered.wait(), 2)
    if mode in ("cancel", "swallow"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    assert (await store.load("id")).steps[
        "target"
    ].compensation_reconciliation_id == "undo-case"
    assert not calls
    await r.close()


async def test_competing_decisions():
    store, calls = InMemorySagaStore(), []
    await store.create(record())
    old = await store.load("id")
    runners = [runner(store, calls) for _ in range(6)]
    results = await asyncio.gather(
        *(invoke(r, old, succeeded=i % 2 == 0) for i, r in enumerate(runners))
    )
    assert results.count(True) == 1
    assert results.count(False) == 5
    assert not calls
    for r in runners:
        await r.close()


async def test_false_fencing_allows_late_compensation_effect():
    entered, release = asyncio.Event(), asyncio.Event()
    store, calls = InMemorySagaStore(), []
    original = runner(store, calls, wait=(entered, release))
    saga_id = await original.start("s")
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    observed = await store.load(saga_id)
    other = runner(store, calls)
    assert await invoke(other, observed)
    await other.recover_compensation_boundary(await store.load(saga_id), **RECOVER)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert [(c[0], c[1]) for c in calls] == [
        ("action", "first"),
        ("action", "target"),
        ("action", "end"),
        ("undo", "first"),
        ("undo", "target"),
    ]
    assert (await store.load(saga_id)).status is SagaStatus.COMPENSATED
    await original.close()
    await other.close()


@pytest.mark.parametrize("defect", ["wrong_error", "pending_label"])
async def test_settled_failure_evidence_and_pending_labels_checked(defect):
    old = record()
    old.steps["first"].status = SagaStepStatus.COMPENSATING
    old.steps["target"].status = SagaStepStatus.FAILED
    old.steps["target"].error = "Saga compensation failed"
    old.steps["target"].compensation_reconciliation_id = "case"
    if defect == "wrong_error":
        old.steps["target"].error = "not the compensation marker"
    else:
        old.steps["first"].compensation_reconciliation_id = "bad"
    store, calls = InMemorySagaStore(), []
    store.save_checkpoint = AsyncMock()
    r = runner(store, calls)
    with pytest.raises(EventStoreError):
        await invoke(r, old, name="first")
    store.save_checkpoint.assert_not_awaited()
    await r.close()


async def test_unknown_provenance_and_local_close_waits():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    old = record()
    old.runner_kind = old.definition_version = None
    store, calls = Paused(), []
    await store.create(old)
    old = await store.load("id")
    r = runner(store, calls)
    task = asyncio.create_task(invoke(r, old))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await invoke(r, old)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    assert await task
    await closing
    assert not calls
