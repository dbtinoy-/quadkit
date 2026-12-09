"""Persist intent before saga action attempts and compensation."""

# ruff: noqa: D103

import asyncio

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaStatus,
    SagaStepResult,
    SagaStepStatus,
    abandon_interrupted,
    saga_step,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio


def make_runner(kind, store, action):
    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            @saga_step("first", max_retries=0)
            async def a(self, ctx):
                return await action(ctx)

        r = SagaManagerProtocol(store)
        r.register(Saga)
    else:

        class Action:
            async def execute(self, ctx):
                return await action(ctx)

            async def compensate(self, ctx):
                return SagaStepResult.Ok()

        r = SagaOrchestrator(store)
        r.define("s", [OrchestratedStep("first", Action())])
    return r


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_action_intent_is_committed_before_effect(kind):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def action(ctx):
        calls.append("effect")
        entered.set()
        await release.wait()
        return SagaStepResult.Ok()

    store = InMemorySagaStore()
    r = make_runner(kind, store, action)
    saga_id = await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    saved = await store.load(saga_id)
    assert saved.status is SagaStatus.RUNNING
    assert saved.steps["first"].status is SagaStepStatus.RUNNING
    assert saved.steps["first"].attempts == 1
    assert saved.steps["first"].started_at is not None
    assert saved.steps["first"].completed_at is None
    release.set()
    await r.close()
    assert calls == ["effect"]
    assert (await store.load(saga_id)).status is SagaStatus.COMPLETED


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("mode", ["error", "cancel"])
async def test_lost_intent_ack_never_invokes_action(kind, mode):
    entered = asyncio.Event()

    class Lost(InMemorySagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            result = await super().save_checkpoint(expected, updated)
            if self.count == 2:
                entered.set()
                if mode == "cancel":
                    await asyncio.Event().wait()
                raise OSError("private")
            return result

    calls = []

    async def action(ctx):
        calls.append("effect")
        return SagaStepResult.Ok()

    store = Lost()
    r = make_runner(kind, store, action)
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 1)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await store.load(saga_id)
    assert saved.steps["first"].status is SagaStepStatus.RUNNING
    assert saved.steps["first"].attempts == 1
    assert calls == []
    await r.close()


async def test_changed_record_after_first_failed_attempt_stops_retry():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=3, retry_delay=0)
        async def run(self, ctx):
            calls.append("effect")
            entered.set()
            await release.wait()
            raise OSError("failure after effect")

    store = InMemorySagaStore()
    r = SagaManagerProtocol(store)
    r.register(Saga)
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 1)
    observed = await store.load(saga_id)
    assert observed.steps["first"].attempts == 1
    # False attestations intentionally exercise the comparison, not safe recovery.
    assert await abandon_interrupted(
        store, observed, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    final = await store.load(saga_id)
    assert final.status is SagaStatus.FAILED
    assert final.steps["first"].attempts == 1
    assert calls == ["effect"]
    await r.close()


async def test_each_retry_persists_attempt_before_call():
    store = InMemorySagaStore()
    seen = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=2, retry_delay=0)
        async def run(self, ctx):
            current = await store.load(ctx.saga_id)
            seen.append(current.steps["first"].attempts)
            if len(seen) < 3:
                raise OSError("transient")
            return SagaStepResult.Ok()

    r = SagaManagerProtocol(store)
    r.register(Saga)
    saga_id = await r.start("s")
    await r.close()
    assert seen == [1, 2, 3]
    saved = await store.load(saga_id)
    assert saved.status is SagaStatus.COMPLETED
    assert saved.steps["first"].attempts == 3


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_compensation_intent_is_checkpointed_before_compensation(kind):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def compensate(ctx):
        calls.append("undo")
        entered.set()
        await release.wait()
        return SagaStepResult.Ok()

    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            @saga_step("first", max_retries=0)
            async def a(self, ctx):
                return SagaStepResult.Ok()

            @saga_step("first", compensation=True)
            async def b(self, ctx):
                return await compensate(ctx)

            @saga_step("second", max_retries=0)
            async def c(self, ctx):
                return SagaStepResult.fail("failure")

        r = SagaManagerProtocol()
        r.register(Saga)
    else:

        class Action:
            def __init__(self, fail=False):
                self.fail = fail

            async def execute(self, ctx):
                return (
                    SagaStepResult.fail("failure") if self.fail else SagaStepResult.Ok()
                )

            async def compensate(self, ctx):
                return await compensate(ctx)

        r = SagaOrchestrator()
        r.define(
            "s",
            [
                OrchestratedStep("first", Action(), next_step="second"),
                OrchestratedStep("second", Action(True)),
            ],
        )
    saga_id = await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    saved = await r._store.load(saga_id)
    assert saved.status is SagaStatus.COMPENSATING
    assert saved.steps["first"].status is SagaStepStatus.COMPENSATING
    release.set()
    await r.close()
    assert calls == ["undo"]
    assert (await r._store.load(saga_id)).status is SagaStatus.COMPENSATED


async def test_graph_parallel_intent_includes_children_before_effects():
    entered, release = asyncio.Event(), asyncio.Event()
    count = 0

    class Action:
        async def execute(self, ctx):
            nonlocal count
            count += 1
            if count == 2:
                entered.set()
            await release.wait()
            return SagaStepResult.Ok()

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    r = SagaOrchestrator()
    r.define(
        "s",
        [
            OrchestratedStep(
                "group",
                Action(),
                parallel=[
                    OrchestratedStep("a", Action()),
                    OrchestratedStep("b", Action()),
                ],
            )
        ],
    )
    saga_id = await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    saved = await r._store.load(saga_id)
    assert set(saved.steps) == {"group", "a", "b"}
    assert all(step.status is SagaStepStatus.RUNNING for step in saved.steps.values())
    assert all(step.attempts == 1 for step in saved.steps.values())
    assert all(step.started_at is not None for step in saved.steps.values())
    assert all(step.completed_at is None for step in saved.steps.values())
    assert count == 2
    release.set()
    await r.close()
    assert set((await r._store.load(saga_id)).steps) == {"group", "a", "b"}


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_changed_state_before_compensation_intent_stops_compensation(kind):
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            step = updated.steps.get("first")
            if step and step.status is SagaStepStatus.COMPENSATING:
                entered.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    store = Paused()
    calls = []
    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            @saga_step("first", max_retries=0)
            async def a(self, ctx):
                return SagaStepResult.Ok()

            @saga_step("first", compensation=True)
            async def b(self, ctx):
                calls.append("undo")
                return SagaStepResult.Ok()

            @saga_step("second", max_retries=0)
            async def c(self, ctx):
                return SagaStepResult.fail("failure")

        r = SagaManagerProtocol(store)
        r.register(Saga)
    else:

        class Action:
            def __init__(self, fail=False):
                self.fail = fail

            async def execute(self, ctx):
                return (
                    SagaStepResult.fail("failure") if self.fail else SagaStepResult.Ok()
                )

            async def compensate(self, ctx):
                calls.append("undo")
                return SagaStepResult.Ok()

        r = SagaOrchestrator(store)
        r.define(
            "s",
            [
                OrchestratedStep("first", Action(), next_step="second"),
                OrchestratedStep("second", Action(True)),
            ],
        )
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 1)
    observed = await store.load(saga_id)
    assert observed.status is SagaStatus.COMPENSATING
    assert observed.steps["first"].status is SagaStepStatus.COMPLETED
    # An intentional false attestation tests the CAS, not operational safety.
    assert await abandon_interrupted(
        store, observed, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert calls == []
    assert (await store.load(saga_id)).status is SagaStatus.FAILED
    await r.close()
