"""Graph compensation recovery classifies only determinable recorded routes."""

# ruff: noqa: D103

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
RECOVER = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_context": True,
}
DECIDE = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_outcome_verified": True,
}


class Action:
    def __init__(self, name, calls):
        self.name, self.calls = name, calls

    async def execute(self, ctx):
        self.calls.append(("action", self.name))
        return SagaStepResult.Ok()

    async def compensate(self, ctx):
        self.calls.append(("undo", self.name, deepcopy(ctx.step_results)))
        return SagaStepResult.Ok()


def runner(store, calls, *, ambiguous_branch=False, ambiguous_second=False):
    r = SagaOrchestrator(store)
    r.define(
        "s",
        [
            OrchestratedStep("first", Action("first", calls), next_step="branch"),
            OrchestratedStep(
                "branch",
                Action("branch", calls),
                next_step="second" if ambiguous_branch else "unused",
                on_failure="second",
            ),
            OrchestratedStep(
                "second",
                Action("second", calls),
                next_step="end",
                on_failure="end" if ambiguous_second else None,
            ),
            OrchestratedStep("end", Action("end", calls)),
            OrchestratedStep("unused", Action("unused", calls)),
        ],
        version="v1",
    )
    return r


def record(first=SagaStepStatus.COMPLETED, second=SagaStepStatus.FAILED):
    now = datetime.now(UTC)

    def step(name, status, output, error=None):
        return SagaStepRecord(name, status, now, now, output, error, 1)

    return SagaRecord(
        "id",
        "s",
        status=SagaStatus.COMPENSATING,
        runner_kind="graph",
        definition_version="v1",
        error="terminal",
        steps={
            "first": step("first", first, {"v": 1}),
            "branch": step(
                "branch",
                SagaStepStatus.FAILED,
                {"not-success": 1},
                "Saga compensation failed",
            ),
            "second": step(
                "second",
                second,
                {"v": 2},
                "Saga compensation failed" if second is SagaStepStatus.FAILED else None,
            ),
            "end": step("end", SagaStepStatus.FAILED, {}, "terminal"),
        },
    )


async def test_routed_forward_failure_and_unlabelled_compensation_failure():
    store, calls = InMemorySagaStore(), []
    await store.create(record())
    r = runner(store, calls)
    await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    saved = await store.load("id")
    assert saved.status is SagaStatus.FAILED
    assert saved.steps["branch"].status is SagaStepStatus.FAILED
    assert saved.steps["second"].compensation_reconciliation_id is None
    assert calls == [("undo", "first", {"first": {"v": 1}, "second": {"v": 2}})]
    await r.close()


async def test_reconcile_compensation_after_routed_failure_and_an_unlabelled_failed_suffix():
    store, calls = InMemorySagaStore(), []
    await store.create(record(first=SagaStepStatus.COMPENSATING))
    r = runner(store, calls)
    old = await store.load("id")
    assert await r.reconcile_leaf_compensation(
        old, "first", succeeded=True, reconciliation_id="case", **DECIDE
    )
    marked = await store.load("id")
    await r.recover_compensation_boundary(marked, **RECOVER)
    assert (await store.load("id")).status is SagaStatus.FAILED
    assert not calls
    await r.close()


@pytest.mark.parametrize(("branch", "second"), [(True, False), (False, True)])
async def test_same_success_and_failure_edge_is_ambiguous_and_refused_before_io(
    branch, second
):
    store, calls = InMemorySagaStore(), []
    await store.create(record())
    r = runner(store, calls, ambiguous_branch=branch, ambiguous_second=second)
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError, match="Invalid graph compensation-boundary"):
        await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


async def test_labelled_failed_compensation_disambiguates_equal_edges():
    old = record()
    old.steps["second"].compensation_reconciliation_id = "case"
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls, ambiguous_second=True)
    await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    assert (await store.load("id")).status is SagaStatus.FAILED
    assert calls[0][0:2] == ("undo", "first")
    await r.close()


async def test_routed_failure_cannot_hide_out_of_order_compensation():
    old = record(first=SagaStepStatus.COMPENSATED, second=SagaStepStatus.COMPLETED)
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls)
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError):
        await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


async def test_reconciliation_refuses_ambiguous_prior_failure():
    store, calls = InMemorySagaStore(), []
    await store.create(record(first=SagaStepStatus.COMPENSATING))
    r = runner(store, calls, ambiguous_second=True)
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError):
        await r.reconcile_leaf_compensation(
            await store.load("id"),
            "first",
            succeeded=True,
            reconciliation_id="case",
            **DECIDE,
        )
    store.save_checkpoint.assert_not_awaited()
    await r.close()


async def test_routed_failure_does_not_hide_inflight_compensation_order_violation():
    old = record(first=SagaStepStatus.COMPENSATED, second=SagaStepStatus.COMPENSATING)
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls)
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError):
        await r.reconcile_leaf_compensation(
            await store.load("id"),
            "second",
            succeeded=True,
            reconciliation_id="case",
            **DECIDE,
        )
    store.save_checkpoint.assert_not_awaited()
    assert not calls
    await r.close()


async def test_action_reconciliation_label_does_not_disambiguate_compensation_failure():
    old = record()
    old.steps["second"].reconciliation_id = "action-case"
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls, ambiguous_second=True)
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError):
        await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    store.save_checkpoint.assert_not_awaited()
    await r.close()


async def test_unlabelled_failure_on_success_path_requires_generic_compensation_error():
    old = record()
    old.steps["second"].error = "unrelated failure"
    store, calls = InMemorySagaStore(), []
    await store.create(old)
    r = runner(store, calls)
    store.save_checkpoint = AsyncMock()
    with pytest.raises(EventStoreError):
        await r.recover_compensation_boundary(await store.load("id"), **RECOVER)
    store.save_checkpoint.assert_not_awaited()
    await r.close()
