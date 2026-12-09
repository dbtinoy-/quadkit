"""Operator-attested graph leaf action outcomes and subsequent recovery."""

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
    def __init__(self, name, effects, fail=False, wait=None):
        self.name, self.effects, self.fail, self.wait = name, effects, fail, wait

    async def execute(self, ctx):
        if self.wait:
            self.wait[0].set()
            await self.wait[1].wait()
        self.effects.append((self.name, deepcopy(ctx.step_results)))
        return (
            SagaStepResult.fail("later failure")
            if self.fail
            else SagaStepResult.Ok({"name": self.name})
        )

    async def compensate(self, ctx):
        self.effects.append(("undo", self.name, deepcopy(ctx.step_results)))
        return SagaStepResult.Ok()


def runner(store, effects, *, wait=None, terminal_failure=False):
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep("first", Action("first", effects), next_step="target"),
            OrchestratedStep(
                "target",
                Action("target", effects, wait=wait),
                next_step="end",
                on_failure=None if terminal_failure else "route",
            ),
            OrchestratedStep("route", Action("route", effects), next_step="end"),
            OrchestratedStep("end", Action("end", effects, fail=True)),
        ],
        version="v1",
    )
    return r


def record():
    now = datetime.now(UTC)
    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.RUNNING,
        runner_kind="graph",
        definition_version="v1",
        steps={
            "first": SagaStepRecord(
                "first", SagaStepStatus.COMPLETED, now, now, {"first": 1}, None, 1
            ),
            "target": SagaStepRecord("target", SagaStepStatus.RUNNING, now, attempts=1),
        },
    )


async def invoke(
    r,
    old,
    *,
    succeeded=True,
    output=None,
    error=None,
    name="target",
    label="case-1",
    flags=None,
):
    return await r.reconcile_leaf_action(
        old,
        name,
        {"ticket": [1]} if output is None else output,
        succeeded=succeeded,
        error=error,
        reconciliation_id=label,
        **(FLAGS if flags is None else flags),
    )


@pytest.mark.parametrize(
    ("succeeded", "terminal"), [(True, False), (False, False), (False, True)]
)
async def test_record_outcome_and_recover_validated_route(succeeded, terminal):
    store, effects = InMemorySagaStore(), []
    await store.create(record())
    old = await store.load("id")
    r = runner(store, effects, terminal_failure=terminal)
    assert await invoke(
        r, old, succeeded=succeeded, error=None if succeeded else "verified failure"
    )
    marked = await store.load("id")
    step = marked.steps["target"]
    assert step.status is (
        SagaStepStatus.COMPLETED if succeeded else SagaStepStatus.FAILED
    )
    assert step.output == {"ticket": [1]}
    assert step.error == (None if succeeded else "verified failure")
    assert step.reconciliation_id == "case-1"
    assert step.completed_at is not None
    assert marked.updated_at > old.updated_at
    assert not effects
    assert not await invoke(r, old, succeeded=succeeded)
    await r.recover_leaf_boundary(marked, **RECOVER)
    final = await store.load("id")
    assert final.status is SagaStatus.COMPENSATED
    assert final.steps["target"].reconciliation_id == "case-1"
    names = [x[:2] for x in effects]
    if succeeded:
        assert names == [
            ("end", {"first": {"first": 1}, "target": {"ticket": [1]}}),
            ("undo", "target"),
            ("undo", "first"),
        ]
    elif terminal:
        assert names == [("undo", "first")]
        assert final.error == "verified failure"
    else:
        assert names == [
            ("route", {"first": {"first": 1}}),
            ("end", {"first": {"first": 1}, "route": {"name": "route"}}),
            ("undo", "route"),
            ("undo", "first"),
        ]
    await r.close()


async def test_first_step_only_and_unknown_provenance():
    old = record()
    old.steps.pop("first")
    old.runner_kind = old.definition_version = None
    store, effects = InMemorySagaStore(), []
    await store.create(old)
    r = SagaOrchestrator(store)
    r.define("s", [OrchestratedStep("target", Action("target", effects))])
    assert await invoke(r, await store.load("id"))
    await r.recover_leaf_boundary(await store.load("id"), **RECOVER)
    assert not effects
    assert (await store.load("id")).status is SagaStatus.COMPLETED
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, 1, None])
async def test_attestations_before_io(flag, bad):
    store, effects = InMemorySagaStore(), []
    store.save_checkpoint = AsyncMock()
    r = runner(store, effects)
    with pytest.raises(ValueError, match="confirmed"):
        await invoke(r, record(), flags=FLAGS | {flag: bad})
    store.save_checkpoint.assert_not_awaited()
    await r.close()


@pytest.mark.parametrize(
    "defect",
    [
        "terminal",
        "compensating",
        "error",
        "completed_at",
        "empty",
        "wrong_name",
        "wrong_order",
        "prior_running",
        "prior_pending",
        "prior_compensating",
        "prior_no_start",
        "prior_no_end",
        "prior_attempt",
        "prior_comp_label",
        "target_done",
        "target_output",
        "target_error",
        "target_end",
        "target_no_start",
        "target_attempt",
        "target_label",
        "target_comp_label",
        "bad_output",
        "bad_error",
        "bad_success",
        "bad_label",
        "date_overflow",
        "wrong_kind",
        "wrong_version",
        "unregistered",
        "parallel",
        "route_mismatch",
    ],
)
async def test_invalid_shapes_and_plans_fail_before_io(defect):
    old = record()
    store, effects = InMemorySagaStore(), []
    r = runner(store, effects)
    store.save_checkpoint = AsyncMock()
    kwargs = {}
    if defect == "terminal":
        old.status = SagaStatus.COMPLETED
    elif defect == "compensating":
        old.status = SagaStatus.COMPENSATING
    elif defect == "error":
        old.error = "x"
    elif defect == "completed_at":
        old.completed_at = datetime.now(UTC)
    elif defect == "empty":
        old.steps.clear()
    elif defect == "wrong_name":
        kwargs["name"] = "first"
    elif defect == "wrong_order":
        old.steps = {"target": old.steps["target"], "first": old.steps["first"]}
    elif defect == "prior_running":
        old.steps["first"].status = SagaStepStatus.RUNNING
    elif defect == "prior_pending":
        old.steps["first"].status = SagaStepStatus.PENDING
    elif defect == "prior_compensating":
        old.steps["first"].status = SagaStepStatus.COMPENSATING
    elif defect == "prior_no_start":
        old.steps["first"].started_at = None
    elif defect == "prior_no_end":
        old.steps["first"].completed_at = None
    elif defect == "prior_attempt":
        old.steps["first"].attempts = 2
    elif defect == "prior_comp_label":
        old.steps["first"].compensation_reconciliation_id = "case"
    elif defect == "target_done":
        old.steps["target"].status = SagaStepStatus.COMPLETED
    elif defect == "target_output":
        old.steps["target"].output = {"x": 1}
    elif defect == "target_error":
        old.steps["target"].error = "x"
    elif defect == "target_end":
        old.steps["target"].completed_at = datetime.now(UTC)
    elif defect == "target_no_start":
        old.steps["target"].started_at = None
    elif defect == "target_attempt":
        old.steps["target"].attempts = 2
    elif defect == "target_label":
        old.steps["target"].reconciliation_id = "case"
    elif defect == "target_comp_label":
        old.steps["target"].compensation_reconciliation_id = "case"
    elif defect == "bad_output":
        kwargs["output"] = {"x": float("nan")}
    elif defect == "bad_error":
        kwargs["error"] = "\ud800"
    elif defect == "bad_success":
        kwargs["succeeded"] = 1
    elif defect == "bad_label":
        kwargs["label"] = " "
    elif defect == "date_overflow":
        old.updated_at = datetime.max.replace(tzinfo=UTC)
    elif defect == "wrong_kind":
        old.runner_kind = "sequential"
    elif defect == "wrong_version":
        old.definition_version = "wrong"
    elif defect == "unregistered":
        r._definitions.clear()
    elif defect == "parallel":
        r.define(
            "s",
            [
                OrchestratedStep("first", Action("first", effects), next_step="target"),
                OrchestratedStep(
                    "target",
                    Action("target", effects),
                    parallel=[OrchestratedStep("child", Action("child", effects))],
                ),
            ],
            version="v1",
        )
    elif defect == "route_mismatch":
        old.steps["first"].status = SagaStepStatus.FAILED
    with pytest.raises(EventStoreError):
        await invoke(r, old, **kwargs)
    store.save_checkpoint.assert_not_awaited()
    assert not effects
    await r.close()


async def test_snapshot_output_detached_and_plan_pinned_before_checkpoint():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    store, effects = Paused(), []
    await store.create(record())
    old = await store.load("id")
    output = {"ticket": [1]}
    r = runner(store, effects)
    task = asyncio.create_task(invoke(r, old, output=output))
    await asyncio.wait_for(entered.wait(), 2)
    output["ticket"].append(2)
    old.steps.clear()
    r.define("s", [OrchestratedStep("other", Action("other", effects))])
    release.set()
    assert await task
    assert (await store.load("id")).steps["target"].output == {"ticket": [1]}
    assert not effects
    await r.close()


@pytest.mark.parametrize("mode", ["raise", "invalid", "cancel", "swallow"])
async def test_ambiguous_acknowledgement_never_starts_effects(mode):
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

    store, effects = Lost(), []
    await store.create(record())
    r = runner(store, effects)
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
    assert (await store.load("id")).steps["target"].reconciliation_id == "case-1"
    assert not effects
    await r.close()


async def test_competing_reconciliations_one_wins():
    store, effects = InMemorySagaStore(), []
    await store.create(record())
    old = await store.load("id")
    runners = [runner(store, effects) for _ in range(6)]
    results = await asyncio.gather(
        *(invoke(r, old, succeeded=i % 2 == 0) for i, r in enumerate(runners))
    )
    assert results.count(True) == 1
    assert results.count(False) == 5
    assert not effects
    for r in runners:
        await r.close()


async def test_false_fencing_allows_late_original_action_after_recovery():
    entered, release = asyncio.Event(), asyncio.Event()
    store, effects = InMemorySagaStore(), []
    original = runner(store, effects, wait=(entered, release))
    saga_id = await original.start("s")
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    observed = await store.load(saga_id)
    other = runner(store, effects)
    assert await invoke(other, observed)
    await other.recover_leaf_boundary(await store.load(saga_id), **RECOVER)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert [x[0] for x in effects] == ["first", "end", "undo", "undo", "target"]
    await original.close()
    await other.close()


async def test_prior_reconciled_failure_routes_to_target():
    store, effects = InMemorySagaStore(), []
    old = record()
    old.steps["first"].status = SagaStepStatus.FAILED
    old.steps["first"].error = "verified"
    old.steps["first"].reconciliation_id = "earlier"
    await store.create(old)
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep("first", Action("first", effects), on_failure="target"),
            OrchestratedStep("target", Action("target", effects)),
        ],
        version="v1",
    )
    assert await invoke(r, await store.load("id"))
    marked = await store.load("id")
    assert marked.steps["first"].reconciliation_id == "earlier"
    await r.recover_leaf_boundary(marked, **RECOVER)
    assert not effects
    assert (await store.load("id")).status is SagaStatus.COMPLETED
    await r.close()


async def test_reconciliation_reservation_blocks_local_work_and_close_waits():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    store, effects = Paused(), []
    await store.create(record())
    old = await store.load("id")
    r = runner(store, effects)
    task = asyncio.create_task(invoke(r, old))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await invoke(r, old)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    assert not task.done()
    release.set()
    assert await task
    await closing
    assert not effects
