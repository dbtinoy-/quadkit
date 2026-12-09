"""Operator-directed recovery of a completed nonparallel graph route."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaContext,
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
    "confirm_context": True,
}


class Action:
    def __init__(self, name, calls, *, fail=False, wait=None):
        self.name, self.calls, self.fail, self.wait = name, calls, fail, wait

    async def execute(self, ctx):
        self.calls.append(
            (
                self.name,
                deepcopy(ctx.data),
                deepcopy(ctx.step_results),
                deepcopy(ctx.metadata),
            )
        )
        if self.wait:
            self.wait[0].set()
            await self.wait[1].wait()
        return (
            SagaStepResult.fail("failure")
            if self.fail
            else SagaStepResult.Ok({"value": self.name})
        )

    async def compensate(self, ctx):
        self.calls.append(("undo", self.name, deepcopy(ctx.step_results)))
        return SagaStepResult.Ok()


def plan(calls, *, wait=None):
    return [
        OrchestratedStep("one", Action("one", calls), next_step="two"),
        OrchestratedStep(
            "two", Action("two", calls), next_step="unused", on_failure="three"
        ),
        OrchestratedStep("three", Action("three", calls, wait=wait), next_step="four"),
        OrchestratedStep("four", Action("four", calls, fail=True)),
        OrchestratedStep("unused", Action("unused", calls)),
    ]


def state(name, status, output=None, error=None):
    now = datetime.now(UTC)
    return SagaStepRecord(name, status, now, now, output or {}, error, 1)


def boundary():
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.RUNNING,
        runner_kind="graph",
        definition_version="v1",
        data={"data": [1]},
        steps={
            "one": state("one", SagaStepStatus.COMPLETED, {"value": "one"}),
            "two": state("two", SagaStepStatus.FAILED, error="known"),
        },
    )


async def make(store, calls, old=None, *, wait=None):
    assert await store.create(old or boundary())
    r = SagaOrchestrator(store)
    r.define("s", plan(calls, wait=wait), version="v1")
    return r, await store.load("id")


async def test_failure_route_resumes_and_compensates_prior_successes_in_reverse():
    store, calls = InMemorySagaStore(), []
    r, old = await make(store, calls)
    await r.recover_leaf_boundary(old, **FLAGS)
    assert calls == [
        ("three", {"data": [1]}, {"one": {"value": "one"}}, {}),
        (
            "four",
            {"data": [1]},
            {"one": {"value": "one"}, "three": {"value": "three"}},
            {},
        ),
        ("undo", "three", {"one": {"value": "one"}, "three": {"value": "three"}}),
        ("undo", "one", {"one": {"value": "one"}, "three": {"value": "three"}}),
    ]
    final = await store.load("id")
    assert final.status is SagaStatus.COMPENSATED
    assert final.steps["two"].status is SagaStepStatus.FAILED
    assert final.steps["one"].status is SagaStepStatus.COMPENSATED
    assert final.error == "failure"
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_leaf_boundary(old, **FLAGS)
    await r.close()


async def test_terminal_failed_leaf_recovers_compensation_without_actions():
    store, calls = InMemorySagaStore(), []
    old = boundary()
    old.steps["three"] = state("three", SagaStepStatus.COMPLETED, {"value": "three"})
    old.steps["four"] = state("four", SagaStepStatus.FAILED, error="terminal")
    r, old = await make(store, calls, old)
    await r.recover_leaf_boundary(old, **FLAGS)
    assert calls == [
        ("undo", "three", {"one": {"value": "one"}, "three": {"value": "three"}}),
        ("undo", "one", {"one": {"value": "one"}, "three": {"value": "three"}}),
    ]
    final = await store.load("id")
    assert final.status is SagaStatus.COMPENSATED
    assert final.error == "terminal"
    await r.close()


async def test_terminal_success_finalizes_without_reinvoking_action():
    store, calls = InMemorySagaStore(), []
    old = boundary()
    old.steps["two"].status = SagaStepStatus.COMPLETED
    old.steps["unused"] = state("unused", SagaStepStatus.COMPLETED, {"v": 1})
    r, old = await make(store, calls, old)
    await r.recover_leaf_boundary(old, **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.COMPLETED
    await r.close()


async def test_supplied_context_replaces_reconstructed_defaults():
    store, calls = InMemorySagaStore(), []
    r, old = await make(store, calls)
    ctx = SagaContext("id", "s", {"manual": [7]}, {"custom": 1}, {"meta": "v"})
    await r.recover_leaf_boundary(old, reconstructed_context=ctx, **FLAGS)
    assert calls[0] == ("three", {"manual": [7]}, {"custom": 1}, {"meta": "v"})
    final = await store.load("id")
    assert final.data == {"data": [1]}
    assert final.steps["one"].output == {"value": "one"}
    await r.close()


async def test_later_parallel_group_runs_and_compensates_new_and_old_leaves():
    store, calls = InMemorySagaStore(), []
    old = boundary()
    del old.steps["two"]
    assert await store.create(old)
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep("one", Action("one", calls), next_step="group"),
            OrchestratedStep(
                "group",
                Action("unused", calls),
                parallel=[
                    OrchestratedStep("left", Action("left", calls)),
                    OrchestratedStep("right", Action("right", calls, fail=True)),
                ],
            ),
        ],
        version="v1",
    )
    await r.recover_leaf_boundary(await store.load("id"), **FLAGS)
    assert [x[0:2] for x in calls if x[0] == "undo"] == [
        ("undo", "left"),
        ("undo", "one"),
    ]
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, None, 1])
async def test_flags_are_exact_and_precede_io(flag, bad):
    store, calls = InMemorySagaStore(), []
    r, old = await make(store, calls)
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    with pytest.raises(ValueError, match="confirmed"):
        await r.recover_leaf_boundary(old, **(FLAGS | {flag: bad}))
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


@pytest.mark.parametrize(
    "defect",
    [
        "empty",
        "pending",
        "compensating",
        "terminal",
        "error",
        "completed_at",
        "running_step",
        "pending_step",
        "compensated_step",
        "no_start",
        "no_end",
        "attempts",
        "wrong_order",
        "wrong_route",
        "extra_after_terminal",
        "unknown_step",
        "invalid_data",
        "invalid_output",
        "wrong_kind",
        "wrong_version",
        "legacy_comp_marker",
        "bad_context",
        "missing_plan",
    ],
)
async def test_invalid_boundary_refused_before_checkpoint(defect):
    store, calls = InMemorySagaStore(), []
    r, old = await make(store, calls)
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    if defect == "empty":
        old.steps.clear()
    elif defect == "pending":
        old.status = SagaStatus.PENDING
    elif defect == "compensating":
        old.status = SagaStatus.COMPENSATING
    elif defect == "terminal":
        old.status = SagaStatus.COMPLETED
    elif defect == "error":
        old.error = "private"
    elif defect == "completed_at":
        old.completed_at = datetime.now(UTC)
    elif defect == "running_step":
        old.steps["two"].status = SagaStepStatus.RUNNING
    elif defect == "pending_step":
        old.steps["two"].status = SagaStepStatus.PENDING
    elif defect == "compensated_step":
        old.steps["one"].status = SagaStepStatus.COMPENSATED
    elif defect == "no_start":
        old.steps["one"].started_at = None
    elif defect == "no_end":
        old.steps["one"].completed_at = None
    elif defect == "attempts":
        old.steps["one"].attempts = 2
    elif defect == "wrong_order":
        old.steps = {"two": old.steps["two"], "one": old.steps["one"]}
    elif defect == "wrong_route":
        old.steps["two"].status = SagaStepStatus.COMPLETED
        old.steps["three"] = state("three", SagaStepStatus.COMPLETED)
    elif defect == "extra_after_terminal":
        old.steps["three"] = state("three", SagaStepStatus.COMPLETED)
        old.steps["four"] = state("four", SagaStepStatus.FAILED)
        old.steps["unused"] = state("unused", SagaStepStatus.COMPLETED)
    elif defect == "unknown_step":
        old.steps["unknown"] = state("unknown", SagaStepStatus.COMPLETED)
    elif defect == "invalid_data":
        old.data["x"] = float("nan")
    elif defect == "invalid_output":
        old.steps["one"].output["x"] = object()
    elif defect == "wrong_kind":
        old.runner_kind = "sequential"
    elif defect == "wrong_version":
        old.definition_version = "v2"
    elif defect == "legacy_comp_marker":
        old.steps["one"].compensation_reconciliation_id = "case"
    elif defect == "missing_plan":
        r._definitions.clear()
    context = SagaContext("wrong", "s") if defect == "bad_context" else None
    with pytest.raises(EventStoreError):
        await r.recover_leaf_boundary(old, reconstructed_context=context, **FLAGS)
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


async def test_previously_recorded_parallel_group_is_refused():
    store, calls = InMemorySagaStore(), []
    old = boundary()
    del old.steps["two"]
    old.steps["group"] = state("group", SagaStepStatus.COMPLETED)
    old.steps["child"] = state("child", SagaStepStatus.COMPLETED)
    assert await store.create(old)
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep("one", Action("one", calls), next_step="group"),
            OrchestratedStep(
                "group",
                Action("unused", calls),
                parallel=[OrchestratedStep("child", Action("child", calls))],
            ),
        ],
        version="v1",
    )
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    with pytest.raises(EventStoreError, match="Invalid graph leaf-boundary"):
        await r.recover_leaf_boundary(await store.load("id"), **FLAGS)
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


@pytest.mark.parametrize("mode", ["raise", "cancel", "invalid"])
async def test_unacknowledged_checkpoint_never_starts_actions(mode):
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

    store, calls = Lost(), []
    r, old = await make(store, calls)
    task = asyncio.create_task(r.recover_leaf_boundary(old, **FLAGS))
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
    assert saved.steps == old.steps
    assert saved.updated_at > old.updated_at
    await r.close()


async def test_same_snapshot_competition_and_close_wait_for_recovery():
    store, calls = InMemorySagaStore(), []
    entered, release = asyncio.Event(), asyncio.Event()
    one, old = await make(store, calls, wait=(entered, release))
    two = SagaOrchestrator(store)
    two.define("s", plan(calls), version="v1")
    task = asyncio.create_task(one.recover_leaf_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await one.recover_leaf_boundary(old, **FLAGS)
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await two.recover_leaf_boundary(old, **FLAGS)
    closing = asyncio.create_task(one.close(cancel=True))
    await asyncio.sleep(0)
    assert not task.done()
    assert not closing.done()
    release.set()
    await task
    await closing
    await two.close()


async def test_snapshot_context_and_plan_are_pinned_before_checkpoint():
    entering, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            if not entering.is_set():
                entering.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    store, calls = Paused(), []
    r, old = await make(store, calls)
    ctx = SagaContext("id", "s", {"manual": [7]}, {"custom": [2]}, {"meta": [3]})
    task = asyncio.create_task(
        r.recover_leaf_boundary(old, reconstructed_context=ctx, **FLAGS)
    )
    await asyncio.wait_for(entering.wait(), 2)
    old.steps.clear()
    ctx.data["manual"].append(8)
    ctx.step_results.clear()
    ctx.metadata.clear()
    r.define("s", [OrchestratedStep("wrong", Action("wrong", calls))], version="other")
    release.set()
    await task
    assert calls[0] == ("three", {"manual": [7]}, {"custom": [2]}, {"meta": [3]})
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


async def test_falsely_attested_fencing_allows_effect_after_checkpoint_conflict():
    store, calls = InMemorySagaStore(), []
    entered, release = asyncio.Event(), asyncio.Event()
    original, old = await make(store, calls)

    class LateAction(Action):
        async def execute(self, ctx):
            entered.set()
            await release.wait()
            calls.append(("late-effect",))
            return SagaStepResult.Ok()

    steps = plan(calls)
    steps[2].action = LateAction("three", calls)
    original.define("s", steps, version="v1")
    task = asyncio.create_task(original.recover_leaf_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    # The new snapshot has an in-flight step: a cooperating recovery refuses it,
    # but an external effect can still occur before the original observes a conflict.
    changed = await store.load("id")
    changed.updated_at = changed.updated_at.replace(year=changed.updated_at.year - 1)
    await store.save(changed)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert [c[0] for c in calls] == ["late-effect"]
    assert (await store.load("id")).steps["three"].status is SagaStepStatus.RUNNING
    await original.close()
