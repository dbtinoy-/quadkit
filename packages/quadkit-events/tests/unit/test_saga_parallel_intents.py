"""Atomic graph parallel-subtree intent and its observation boundaries."""

import asyncio

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaStatus,
    SagaStepResult,
    SagaStepStatus,
    abandon_interrupted,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio


class Action:
    def __init__(self, run):
        self.run = run

    async def execute(self, ctx):
        return await self.run(ctx)

    async def compensate(self, ctx):
        return SagaStepResult.Ok()


def graph(run):
    action = Action(run)
    return [
        OrchestratedStep(
            "group",
            action,
            parallel=[
                OrchestratedStep("a", action),
                OrchestratedStep(
                    "nested",
                    action,
                    parallel=[
                        OrchestratedStep("b", action),
                        OrchestratedStep("c", action),
                    ],
                ),
            ],
        )
    ]


def assert_intents(record):
    assert set(record.steps) == {"group", "a", "nested", "b", "c"}
    assert all(x.status is SagaStepStatus.RUNNING for x in record.steps.values())
    assert all(
        x.attempts == 1 and x.started_at and x.completed_at is None
        for x in record.steps.values()
    )
    assert len({x.started_at for x in record.steps.values()}) == 1


async def test_subtree_intents_are_atomic_and_completions_wait_for_group_join():
    entered = asyncio.Event()
    release = asyncio.Event()
    seen = []
    store = InMemorySagaStore()

    async def run(ctx):
        seen.append(await store.load(ctx.saga_id))
        if len(seen) == 3:
            entered.set()
        if len(seen) == 1:
            return SagaStepResult.Ok({"fast": True})
        await release.wait()
        return SagaStepResult.Ok()

    runner = SagaOrchestrator(store)
    runner.define("s", graph(run))
    saga_id = await runner.start("s")
    await asyncio.wait_for(entered.wait(), 2)
    assert len(seen) == 3
    for record in seen:
        assert_intents(record)
    assert_intents(await store.load(saga_id))
    release.set()
    await runner.close()
    final = await store.load(saga_id)
    assert final.status is SagaStatus.COMPLETED
    assert all(x.status is SagaStepStatus.COMPLETED for x in final.steps.values())


@pytest.mark.parametrize("mode", ["reject", "invalid", "raise", "cancel"])
async def test_no_child_is_scheduled_after_failed_or_uncertain_subtree_intent(
    mode, monkeypatch
):
    entered = asyncio.Event()

    class Store(InMemorySagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            if self.count == 2 and mode in ("reject", "invalid"):
                return False if mode == "reject" else None
            result = await super().save_checkpoint(expected, updated)
            if self.count == 2:
                entered.set()
                if mode == "cancel":
                    await asyncio.Event().wait()
                if mode == "raise":
                    raise OSError("private response")
            return result

    calls = []

    async def run(ctx):
        calls.append("effect")
        return SagaStepResult.Ok()

    store = Store()
    runner = SagaOrchestrator(store)
    runner.define("s", graph(run))
    saga_id = await runner.start("s")
    task = next(iter(runner._background_tasks))
    real_create = asyncio.create_task
    created = []

    def capture(coro, *args, **kwargs):
        created.append(coro)
        return real_create(coro, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", capture)
    if mode == "cancel":
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError):
            await task
    assert not created
    assert not calls
    record = await store.load(saga_id)
    assert record.status is SagaStatus.RUNNING
    if mode in ("raise", "cancel"):
        assert_intents(record)  # committed intent is not proof of task creation
    else:
        assert record.steps == {}
    await runner.close()


async def test_abandon_during_parallel_work_does_not_undo_running_effects():
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    async def run(ctx):
        effects.append("effect")
        if len(effects) == 3:
            entered.set()
        await release.wait()
        return SagaStepResult.Ok()

    store = InMemorySagaStore()
    runner = SagaOrchestrator(store)
    runner.define("s", graph(run))
    saga_id = await runner.start("s")
    task = next(iter(runner._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    snapshot = await store.load(saga_id)
    assert_intents(snapshot)
    # Deliberately false attestations: these effects are still running.
    assert await abandon_interrupted(
        store, snapshot, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert len(effects) == 3
    assert_intents(await store.load(saga_id))
    assert (await store.load(saga_id)).status is SagaStatus.FAILED
    await runner.close()
