"""Graph admission, partial parallel success, compensation and cancellation."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore
from quadkit.events.sagas.types import SagaStatus, SagaStepStatus


class Action:
    def __init__(self, execute=None, compensate=None):
        async def run(ctx):
            return await execute(ctx) if execute else SagaStepResult.Ok()

        async def undo(ctx):
            return await compensate(ctx) if compensate else SagaStepResult.Ok()

        self.execute = AsyncMock(side_effect=run)
        self.compensate = AsyncMock(side_effect=undo)


async def finish(orchestrator):
    await asyncio.gather(*tuple(orchestrator._background_tasks))


def step(name, **kwargs):
    return OrchestratedStep(name, Action(), **kwargs)


@pytest.mark.parametrize(
    "defect",
    [
        "empty",
        "invalid_name",
        "duplicate",
        "child_duplicate",
        "bad_target",
        "cycle",
        "failure_cycle",
        "child_transition",
        "bad_parallel",
        "bad_action",
        "tree_cycle",
    ],
)
def test_bad_plan_rejected_without_replacing_existing(defect):
    orch = SagaOrchestrator()
    orch.define("saga", [step("old")])
    before = orch._definitions["saga"]
    a, b = step("a"), step("b")
    steps = [a, b]
    if defect == "empty":
        steps = []
    elif defect == "invalid_name":
        a.name = " "
    elif defect == "duplicate":
        b.name = "a"
    elif defect == "child_duplicate":
        a.parallel = [step("b")]
    elif defect == "bad_target":
        a.next_step = "missing"
    elif defect == "cycle":
        a.next_step = "b"
        b.next_step = "a"
    elif defect == "failure_cycle":
        a.on_failure = "b"
        b.next_step = "a"
    elif defect == "child_transition":
        a.parallel = [step("child", next_step="b")]
    elif defect == "bad_parallel":
        a.parallel = None
    elif defect == "bad_action":
        a.action = object()
    else:
        a.parallel = [a]
    with pytest.raises((ValueError, TypeError)):
        orch.define("saga", steps)
    assert orch._definitions["saga"] is before


def test_parallel_nesting_bound_and_deep_transition_graph():
    root = step("root")
    current = root
    for index in range(65):
        child = step(str(index))
        current.parallel = [child]
        current = child
    with pytest.raises(ValueError, match="nesting"):
        SagaOrchestrator().define("s", [root])
    graph = [
        step(str(i), next_step=str(i + 1) if i < 1999 else None) for i in range(2000)
    ]
    SagaOrchestrator().define("s", graph)


@pytest.mark.asyncio
async def test_parallel_partial_failure_compensates_leaves_in_actual_completion_order():
    second_done = asyncio.Event()
    undone = []

    async def slow(ctx):
        await second_done.wait()
        return SagaStepResult.Ok({"same": "slow"})

    async def fast(ctx):
        second_done.set()
        return SagaStepResult.Ok({"same": "fast"})

    async def fail(ctx):
        await second_done.wait()
        return SagaStepResult.fail("expected failure")

    async def undo(name, ctx):
        undone.append(name)
        return SagaStepResult.Ok()

    slow_action = Action(slow, lambda ctx: undo("slow", ctx))
    fast_action = Action(fast, lambda ctx: undo("fast", ctx))
    failed_action = Action(fail)
    parent_action = Action()
    nested_action = Action()
    group = OrchestratedStep(
        "group",
        parent_action,
        parallel=[
            OrchestratedStep("slow", slow_action),
            OrchestratedStep(
                "nested",
                nested_action,
                parallel=[
                    OrchestratedStep("fast", fast_action),
                    OrchestratedStep("fail", failed_action),
                ],
            ),
        ],
    )
    store = InMemorySagaStore()
    orch = SagaOrchestrator(store)
    orch.define("saga", [group])
    saga_id = await orch.start("saga")
    await finish(orch)
    record = await store.load(saga_id)
    assert record.status is SagaStatus.COMPENSATED
    assert record.completed_at is not None
    assert undone == ["slow", "fast"]
    assert record.steps["slow"].status is SagaStepStatus.COMPENSATED
    assert record.steps["fast"].status is SagaStepStatus.COMPENSATED
    assert record.steps["fail"].error == "expected failure"
    assert record.steps["group"].status is SagaStepStatus.FAILED
    parent_action.execute.assert_not_awaited()
    parent_action.compensate.assert_not_awaited()
    nested_action.compensate.assert_not_awaited()
    failed_action.compensate.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_transition_failure_route_and_output_merge():
    observed = []

    async def observe(ctx):
        observed.append((ctx.step_results.copy(), ctx.data.copy()))
        return SagaStepResult.Ok()

    first = OrchestratedStep(
        "group",
        Action(),
        next_step="bad",
        parallel=[
            OrchestratedStep(
                "left",
                Action(
                    lambda _ctx: asyncio.sleep(0, result=SagaStepResult.Ok({"k": 1}))
                ),
            ),
            OrchestratedStep(
                "right",
                Action(
                    lambda _ctx: asyncio.sleep(0, result=SagaStepResult.Ok({"k": 2}))
                ),
            ),
        ],
    )
    bad = OrchestratedStep(
        "bad",
        Action(lambda _ctx: asyncio.sleep(0, result=SagaStepResult.fail("known"))),
        on_failure="recover",
    )
    recover = OrchestratedStep("recover", Action(observe))
    store = InMemorySagaStore()
    orch = SagaOrchestrator(store)
    orch.define("saga", [first, bad, recover])
    identity = await orch.start("saga", {"x": 1})
    await finish(orch)
    record = await store.load(identity)
    assert record.status is SagaStatus.COMPLETED
    assert record.steps["bad"].status is SagaStepStatus.FAILED
    assert record.steps["group"].output == {"k": 2}
    assert observed[0][0]["group"] == {"k": 2}
    assert observed[0][0]["left"] == {"k": 1}
    assert observed[0][1] == {"x": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", [None, True, SagaStepResult(1), SagaStepResult.fail("failed"), "raise"]
)
async def test_compensation_failure_does_not_skip_earlier_compensations(outcome):
    calls = []

    async def undo_first(ctx):
        calls.append("first")
        return SagaStepResult.Ok()

    async def undo_second(ctx):
        calls.append("second")
        if outcome == "raise":
            raise RuntimeError("private secret")
        return outcome

    store = InMemorySagaStore()
    orch = SagaOrchestrator(store)
    orch.define(
        "s",
        [
            OrchestratedStep(
                "first", Action(compensate=undo_first), next_step="second"
            ),
            OrchestratedStep(
                "second", Action(compensate=undo_second), next_step="third"
            ),
            OrchestratedStep(
                "third",
                Action(
                    lambda _ctx: asyncio.sleep(
                        0, result=SagaStepResult.fail("business error")
                    )
                ),
            ),
        ],
    )
    identity = await orch.start("s")
    await finish(orch)
    record = await store.load(identity)
    assert calls == ["second", "first"]
    assert record.status is SagaStatus.FAILED
    assert record.error == "business error"
    assert record.steps["second"].error == "Saga compensation failed"
    assert record.steps["first"].status is SagaStepStatus.COMPENSATED
    assert record.completed_at is not None
    assert "private secret" not in repr(record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [None, True, {}, SagaStepResult(1), SagaStepResult(True, output=None)]
)
async def test_invalid_action_results_are_failures(bad):
    orch = SagaOrchestrator()
    action = Action(lambda _ctx: asyncio.sleep(0, result=bad))
    orch.define("s", [OrchestratedStep("x", action)])
    identity = await orch.start("s")
    await finish(orch)
    record = await orch._store.load(identity)
    assert record.status is SagaStatus.COMPENSATED
    assert record.error == "Invalid saga step result"
    assert record.steps["x"].completed_at is not None
    action.compensate.assert_not_awaited()


@pytest.mark.asyncio
async def test_raised_action_redacts_exception():
    async def fail(ctx):
        raise ValueError("private secret")

    orch = SagaOrchestrator()
    orch.define("s", [OrchestratedStep("x", Action(fail))])
    identity = await orch.start("s")
    await finish(orch)
    record = await orch._store.load(identity)
    assert record.error == "Saga step failed"
    assert "private secret" not in repr(record)


@pytest.mark.asyncio
async def test_plan_snapshot_and_pinning_during_admission():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class DelayedStore(InMemorySagaStore):
        async def create(self, record):
            entered.set()
            await release.wait()
            return await super().create(record)

    async def first(ctx):
        calls.append("first")
        return SagaStepResult.Ok()

    async def replacement(ctx):
        calls.append("replacement")
        return SagaStepResult.Ok()

    definition = OrchestratedStep("old", Action(first))
    orch = SagaOrchestrator(DelayedStore())
    orch.define("s", [definition])
    pending = asyncio.create_task(orch.start("s"))
    await entered.wait()
    definition.name = "mutated"
    definition.action = Action(replacement)
    orch.define("s", [OrchestratedStep("new", Action(replacement))])
    release.set()
    await pending
    await finish(orch)
    assert calls == ["first"]


@pytest.mark.asyncio
async def test_parallel_repeated_cancellation_joins_children():
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def worker(ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
        return SagaStepResult.Ok()

    orch = SagaOrchestrator()
    orch.define(
        "s",
        [
            OrchestratedStep(
                "group", Action(), parallel=[OrchestratedStep("worker", Action(worker))]
            )
        ],
    )
    await orch.start("s")
    task = next(iter(orch._background_tasks))
    await started.wait()
    task.cancel()
    await cleaning.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_child_cancellation_propagates_after_other_child_finishes():
    ready = asyncio.Event()
    release = asyncio.Event()

    async def cancel(_ctx):
        await ready.wait()
        raise asyncio.CancelledError

    async def other(_ctx):
        ready.set()
        await release.wait()
        return SagaStepResult.Ok()

    orch = SagaOrchestrator()
    orch.define(
        "s",
        [
            OrchestratedStep(
                "group",
                Action(),
                parallel=[
                    OrchestratedStep("cancel", Action(cancel)),
                    OrchestratedStep("other", Action(other)),
                ],
            )
        ],
    )
    await orch.start("s")
    task = next(iter(orch._background_tasks))
    await ready.wait()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_store_failure_interrupts_compensation_without_falsely_reporting_success():
    class FailingStore(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            if updated.status is SagaStatus.COMPENSATING:
                raise RuntimeError("database down")
            return await super().save_checkpoint(expected, updated)

    first = Action()
    orch = SagaOrchestrator(FailingStore())
    orch.define(
        "s",
        [
            OrchestratedStep("a", first, next_step="b"),
            OrchestratedStep(
                "b",
                Action(
                    lambda _ctx: asyncio.sleep(0, result=SagaStepResult.fail("failure"))
                ),
            ),
        ],
    )
    identity = await orch.start("s")
    task = next(iter(orch._background_tasks))
    with pytest.raises(EventStoreError, match="checkpoint failed") as exc:
        await task
    assert "database down" not in str(exc.value)
    state = await orch._store.load(identity)
    assert state.status is SagaStatus.RUNNING
    first.compensate.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_task_creation_failure_closes_and_joins_owned_children(
    monkeypatch,
):
    orch = SagaOrchestrator()
    orch.define(
        "s", [OrchestratedStep("group", Action(), parallel=[step("one"), step("two")])]
    )
    identity = await orch.start("s")
    task = next(iter(orch._background_tasks))
    real_create = asyncio.create_task
    scheduled = []
    refused = []

    def create(coro, *args, **kwargs):
        if scheduled:
            refused.append(coro)
            raise RuntimeError("task creation failed")
        child = real_create(coro, *args, **kwargs)
        scheduled.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_task", create)
    with pytest.raises(RuntimeError, match="task creation failed"):
        await task
    assert scheduled[0].done()
    assert refused[0].cr_frame is None
    saved = await orch._store.load(identity)
    assert saved.status is SagaStatus.RUNNING
    # Group intent was committed before even the first task was scheduled.
    assert set(saved.steps) == {"group", "one", "two"}
    assert all(s.status is SagaStepStatus.RUNNING for s in saved.steps.values())


@pytest.mark.asyncio
async def test_recovery_followed_by_failure_compensates_successful_parallel_sibling():
    calls = []

    async def undo(_ctx):
        calls.append("undo")
        return SagaStepResult.Ok()

    async def fail(_ctx):
        return SagaStepResult.fail("failure")

    orch = SagaOrchestrator()
    orch.define(
        "s",
        [
            OrchestratedStep(
                "group",
                Action(),
                on_failure="recovery",
                parallel=[
                    OrchestratedStep("succeeded", Action(compensate=undo)),
                    OrchestratedStep("failed", Action(fail)),
                ],
            ),
            OrchestratedStep("recovery", Action(fail)),
        ],
    )
    identity = await orch.start("s")
    await finish(orch)
    state = await orch._store.load(identity)
    assert state.status is SagaStatus.COMPENSATED
    assert state.steps["succeeded"].status is SagaStepStatus.COMPENSATED
    assert calls == ["undo"]


@pytest.mark.asyncio
async def test_cancellation_during_compensation_propagates_and_remains_compensating():
    entering = asyncio.Event()

    async def undo(_ctx):
        entering.set()
        await asyncio.Event().wait()
        return SagaStepResult.Ok()

    orch = SagaOrchestrator()
    orch.define(
        "s",
        [
            OrchestratedStep("a", Action(compensate=undo), next_step="b"),
            OrchestratedStep(
                "b",
                Action(lambda _ctx: asyncio.sleep(0, result=SagaStepResult.fail("no"))),
            ),
        ],
    )
    identity = await orch.start("s")
    task = next(iter(orch._background_tasks))
    await entering.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await orch._store.load(identity)
    assert state.status is SagaStatus.COMPENSATING
    assert state.steps["a"].status is SagaStepStatus.COMPENSATING
