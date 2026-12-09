"""Manual recovery of an unambiguous graph compensation boundary."""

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
        self.calls.append(("action", self.name))
        return SagaStepResult.Ok()

    async def compensate(self, ctx):
        self.calls.append(
            (
                "undo",
                self.name,
                deepcopy(ctx.data),
                deepcopy(ctx.step_results),
                deepcopy(ctx.metadata),
            )
        )
        if self.wait:
            self.wait[0].set()
            await self.wait[1].wait()
        return SagaStepResult.fail("bad") if self.fail else SagaStepResult.Ok()


def runner(store, calls, *, fail=False, wait=None):
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep(
                "z-first",
                Action("first", calls, fail=fail, wait=wait),
                next_step="a-second",
            ),
            OrchestratedStep("a-second", Action("second", calls), next_step="end"),
            OrchestratedStep("end", Action("end", calls)),
        ],
        version="v1",
    )
    return r


def record(first=SagaStepStatus.COMPLETED, second=SagaStepStatus.COMPENSATED):
    now = datetime.now(UTC)
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.COMPENSATING,
        runner_kind="graph",
        definition_version="v1",
        data={"data": [1]},
        error="failed",
        steps={
            "z-first": SagaStepRecord(
                "z-first",
                first,
                now,
                now,
                {"v": "first"},
                None,
                1,
                reconciliation_id="case-first",
            ),
            "a-second": SagaStepRecord(
                "a-second", second, now, now, {"v": "second"}, None, 1
            ),
            "end": SagaStepRecord(
                "end",
                SagaStepStatus.FAILED,
                now,
                now,
                {"failed-output": 1},
                "failed",
                1,
                reconciliation_id="case-end",
            ),
        },
    )


async def setup(store, calls, rec=None, **kwargs):
    assert await store.create(rec or record())
    return runner(store, calls, **kwargs), await store.load("id")


@pytest.mark.parametrize("fail", [False, True])
async def test_recover_only_pending_reverse_and_preserve_outputs(fail):
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls, fail=fail)
    await r.recover_compensation_boundary(old, **FLAGS)
    assert calls == [
        (
            "undo",
            "first",
            {"data": [1]},
            {"z-first": {"v": "first"}, "a-second": {"v": "second"}},
            {},
        )
    ]
    final = await store.load("id")
    assert final.status is (SagaStatus.FAILED if fail else SagaStatus.COMPENSATED)
    assert final.error == "failed"
    assert final.steps["z-first"].reconciliation_id == "case-first"
    assert final.steps["end"].reconciliation_id == "case-end"
    assert final.steps["a-second"].status is SagaStepStatus.COMPENSATED
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_compensation_boundary(old, **FLAGS)
    await r.close()


async def test_pending_reverse_order_and_all_settled_finalization():
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls, record(second=SagaStepStatus.COMPLETED))
    await r.recover_compensation_boundary(old, **FLAGS)
    assert [x[1] for x in calls] == ["second", "first"]
    await r.close()
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls, record(first=SagaStepStatus.COMPENSATED))
    await r.recover_compensation_boundary(old, **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


async def test_empty_success_route_and_unknown_provenance():
    old = record()
    old.steps = {"end": old.steps["end"]}
    old.runner_kind = old.definition_version = None
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = SagaOrchestrator(store)
    r.define("s", [OrchestratedStep("end", Action("end", calls))])
    await r.recover_compensation_boundary(await store.load("id"), **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


async def test_explicit_context_replaces_defaults():
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls)
    ctx = SagaContext("id", "s", {"manual": [1]}, {"different": 2}, {"meta": 3})
    await r.recover_compensation_boundary(old, reconstructed_context=ctx, **FLAGS)
    assert calls == [("undo", "first", {"manual": [1]}, {"different": 2}, {"meta": 3})]
    final = await store.load("id")
    assert final.data == old.data
    assert final.steps["z-first"].output == old.steps["z-first"].output
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, None, 1])
async def test_exact_attestations_precede_io(flag, bad):
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls)
    store.save_checkpoint = AsyncMock()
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
        "wrong_error",
        "missing_final",
        "final_running",
        "final_compensated",
        "routed_failure",
        "first_failed",
        "second_failed",
        "first_running",
        "first_compensating",
        "pending_after_settled",
        "wrong_order",
        "unknown",
        "attempts",
        "no_start",
        "no_completion",
        "comp_label",
        "nonjson",
        "kind",
        "version",
        "parallel",
        "context",
        "missing_plan",
    ],
)
async def test_invalid_ambiguous_or_parallel_snapshots_rejected_before_io(defect):
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls)
    store.save_checkpoint = AsyncMock()
    if defect == "running":
        old.status = SagaStatus.RUNNING
    elif defect == "terminal":
        old.status = SagaStatus.FAILED
    elif defect == "empty":
        old.steps.clear()
    elif defect == "wrong_error":
        old.error = "other"
    elif defect == "missing_final":
        old.steps.pop("end")
    elif defect == "final_running":
        old.steps["end"].status = SagaStepStatus.RUNNING
    elif defect == "final_compensated":
        old.steps["end"].status = SagaStepStatus.COMPENSATED
    elif defect == "routed_failure":
        r.define(
            "s",
            [
                OrchestratedStep(
                    "z-first", Action("first", calls), next_step="a-second"
                ),
                OrchestratedStep("a-second", Action("second", calls), next_step="end"),
                OrchestratedStep("end", Action("end", calls), on_failure="other"),
                OrchestratedStep("other", Action("other", calls)),
            ],
            version="v1",
        )
    elif defect == "first_failed":
        old.steps["z-first"].status = SagaStepStatus.FAILED
    elif defect == "second_failed":
        old.steps["a-second"].status = SagaStepStatus.FAILED
    elif defect == "first_running":
        old.steps["z-first"].status = SagaStepStatus.RUNNING
    elif defect == "first_compensating":
        old.steps["z-first"].status = SagaStepStatus.COMPENSATING
    elif defect == "pending_after_settled":
        old.steps["z-first"].status = SagaStepStatus.COMPENSATED
        old.steps["a-second"].status = SagaStepStatus.COMPLETED
    elif defect == "wrong_order":
        old.steps = {
            "a-second": old.steps["a-second"],
            "z-first": old.steps["z-first"],
            "end": old.steps["end"],
        }
    elif defect == "unknown":
        old.steps["wrong"] = old.steps.pop("end")
        old.steps["wrong"].step_name = "wrong"
    elif defect == "attempts":
        old.steps["a-second"].attempts = 2
    elif defect == "no_start":
        old.steps["a-second"].started_at = None
    elif defect == "no_completion":
        old.steps["a-second"].completed_at = None
    elif defect == "comp_label":
        old.steps["z-first"].compensation_reconciliation_id = "case"
    elif defect == "nonjson":
        old.steps["z-first"].output["x"] = float("nan")
    elif defect == "kind":
        old.runner_kind = "sequential"
    elif defect == "version":
        old.definition_version = "wrong"
    elif defect == "parallel":
        r.define(
            "s",
            [
                OrchestratedStep(
                    "z-first", Action("first", calls), next_step="a-second"
                ),
                OrchestratedStep(
                    "a-second",
                    Action("second", calls),
                    next_step="end",
                    parallel=[OrchestratedStep("child", Action("child", calls))],
                ),
                OrchestratedStep("end", Action("end", calls)),
            ],
            version="v1",
        )
    elif defect == "missing_plan":
        r._definitions.clear()
    context = SagaContext("wrong", "s") if defect == "context" else None
    with pytest.raises(EventStoreError):
        await r.recover_compensation_boundary(
            old, reconstructed_context=context, **FLAGS
        )
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


async def test_snapshot_context_and_plan_pinned_before_first_checkpoint():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    store, calls = Paused(), []
    r, old = await setup(store, calls)
    ctx = SagaContext("id", "s", {"x": [1]}, {"y": [2]}, {"z": [3]})
    task = asyncio.create_task(
        r.recover_compensation_boundary(old, reconstructed_context=ctx, **FLAGS)
    )
    await asyncio.wait_for(entered.wait(), 2)
    old.steps.clear()
    ctx.data["x"].append(9)
    ctx.step_results.clear()
    ctx.metadata.clear()
    r.define("s", [OrchestratedStep("wrong", Action("wrong", calls))])
    release.set()
    await task
    assert calls == [("undo", "first", {"x": [1]}, {"y": [2]}, {"z": [3]})]
    await r.close()


@pytest.mark.parametrize("mode", ["raise", "invalid", "cancel", "swallow"])
async def test_unknown_checkpoint_outcome_never_starts_compensation(mode):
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
    r, old = await setup(store, calls)
    task = asyncio.create_task(r.recover_compensation_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    if mode in ("cancel", "swallow"):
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


async def test_competing_recoveries_and_close():
    store, calls = InMemorySagaStore(), []
    entered, release = asyncio.Event(), asyncio.Event()
    one, old = await setup(store, calls, wait=(entered, release))
    two = runner(store, calls)
    task = asyncio.create_task(one.recover_compensation_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await one.recover_compensation_boundary(old, **FLAGS)
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await two.recover_compensation_boundary(old, **FLAGS)
    closing = asyncio.create_task(one.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await task
    await closing
    await two.close()


async def test_false_fencing_cannot_prevent_late_compensation_effect():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    store = InMemorySagaStore()
    r, old = await setup(store, calls)

    class Late(Action):
        async def compensate(self, ctx):
            entered.set()
            await release.wait()
            calls.append(("late undo effect",))
            return SagaStepResult.Ok()

    r.define(
        "s",
        [
            OrchestratedStep("z-first", Late("first", calls), next_step="a-second"),
            OrchestratedStep("a-second", Action("second", calls), next_step="end"),
            OrchestratedStep("end", Action("end", calls)),
        ],
        version="v1",
    )
    task = asyncio.create_task(r.recover_compensation_boundary(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    changed = await store.load("id")
    changed.updated_at = changed.updated_at.replace(year=changed.updated_at.year - 1)
    await store.save(changed)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert calls == [("late undo effect",)]
    assert (await store.load("id")).steps[
        "z-first"
    ].status is SagaStepStatus.COMPENSATING
    await r.close()


async def test_new_failed_compensation_does_not_stop_remaining_attempts():
    store, calls = InMemorySagaStore(), []
    r, old = await setup(store, calls, record(second=SagaStepStatus.COMPLETED))
    r.define(
        "s",
        [
            OrchestratedStep("z-first", Action("first", calls), next_step="a-second"),
            OrchestratedStep(
                "a-second", Action("second", calls, fail=True), next_step="end"
            ),
            OrchestratedStep("end", Action("end", calls)),
        ],
        version="v1",
    )
    await r.recover_compensation_boundary(old, **FLAGS)
    assert [c[1] for c in calls] == ["second", "first"]
    final = await store.load("id")
    assert final.status is SagaStatus.FAILED
    assert final.steps["a-second"].status is SagaStepStatus.FAILED
    assert final.steps["z-first"].status is SagaStepStatus.COMPENSATED
    await r.close()
