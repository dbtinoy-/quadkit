"""Saga runners own shutdown, including in-flight admissions and recoveries."""

# ruff: noqa: D103

import asyncio

import pytest

from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStatus

pytestmark = pytest.mark.asyncio


def runner(kind, action, store=None):
    if kind == "sequential":
        manager = SagaManagerProtocol(store)

        class Saga(SagaBase):
            name = "s"

            @saga_step("action", max_retries=0)
            async def run(self, ctx):
                return await action(ctx)

        manager.register(Saga)
        return manager

    class Action:
        async def execute(self, ctx):
            return await action(ctx)

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    orchestrator = SagaOrchestrator(store)
    orchestrator.define("s", [OrchestratedStep("action", Action())])
    return orchestrator


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_close_drains_and_permanently_rejects_new_admission(kind):
    entered, release = asyncio.Event(), asyncio.Event()

    async def action(ctx):
        entered.set()
        await release.wait()
        return SagaStepResult.Ok()

    r = runner(kind, action)
    saga_id = await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    closing = asyncio.create_task(r.close())
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="closing or closed"):
        await r.start("s")
    assert not closing.done()
    release.set()
    await asyncio.wait_for(closing, 1)
    assert (await r._store.load(saga_id)).status is SagaStatus.COMPLETED
    assert not r._background_tasks
    await r.close()
    with pytest.raises(RuntimeError, match="closing or closed"):
        await r.start("s")


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_close_cancel_joins_resistant_cleanup_even_if_waiters_cancel(kind):
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = []

    async def action(ctx):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append(1)
            cleaning.set()
            await release.wait()
            raise

    r = runner(kind, action)
    saga_id = await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    first = asyncio.create_task(r.close(cancel=True))
    await asyncio.wait_for(cleaning.wait(), 1)
    second = asyncio.create_task(r.close(cancel=True))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.sleep(0)
    assert not second.done()
    assert cancellations == [1]
    release.set()
    await asyncio.wait_for(second, 1)
    assert not r._background_tasks
    assert (await r._store.load(saga_id)).status is SagaStatus.RUNNING


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_cancel_can_escalate_a_prior_drain(kind):
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def action(ctx):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    r = runner(kind, action)
    await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    draining = asyncio.create_task(r.close())
    await asyncio.sleep(0)
    assert not draining.done()
    await asyncio.wait_for(r.close(cancel=True), 1)
    await asyncio.wait_for(draining, 1)
    assert cancelled.is_set()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_close_waits_for_admission_and_cancels_late_created_task(kind):
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedStore(InMemorySagaStore):
        async def create(self, record):
            result = await super().create(record)
            entered.set()
            await release.wait()
            return result

    calls = []

    async def action(ctx):
        calls.append(1)
        return SagaStepResult.Ok()

    store = PausedStore()
    r = runner(kind, action, store)
    start = asyncio.create_task(r.start("s"))
    await asyncio.wait_for(entered.wait(), 1)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    saga_id = await start
    await asyncio.wait_for(closing, 1)
    assert calls == []
    assert (await store.load(saga_id)).status is SagaStatus.PENDING
    assert not r._background_tasks


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_self_close_is_rejected_without_closing_runner(kind):
    results = []

    async def action(ctx):
        with pytest.raises(RuntimeError, match="own runner"):
            await r.close()
        results.append("ok")
        return SagaStepResult.Ok()

    r = runner(kind, action)
    saga_id = await r.start("s")
    await asyncio.gather(*r._background_tasks)
    assert (await r._store.load(saga_id)).status is SagaStatus.COMPLETED
    assert results == ["ok"]
    await r.close()


async def test_close_waits_but_does_not_cancel_caller_owned_recovery():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def action(ctx):
        entered.set()
        await release.wait()
        calls.append(1)
        return SagaStepResult.Ok()

    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s"))
    r = runner("sequential", action, store)
    recovery = asyncio.create_task(
        r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    )
    await asyncio.wait_for(entered.wait(), 1)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    assert not recovery.cancelled()
    with pytest.raises(RuntimeError, match="closing or closed"):
        await r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    release.set()
    await asyncio.gather(recovery, closing)
    assert calls == [1]
    assert (await store.load("id")).status is SagaStatus.COMPLETED


async def test_store_reentry_close_is_rejected_without_deadlock():
    class Reentrant(InMemorySagaStore):
        async def create(self, record):
            with pytest.raises(RuntimeError, match="own runner"):
                await r.close()
            return await super().create(record)

    async def action(ctx):
        return SagaStepResult.Ok()

    r = runner("sequential", action, Reentrant())
    await r.start("s")
    await asyncio.gather(*r._background_tasks)
    await r.close()


async def test_invalid_close_argument_and_event_loop_binding():
    async def action(ctx):
        return SagaStepResult.Ok()

    r = runner("sequential", action)
    with pytest.raises(ValueError, match="boolean"):
        await r.close(cancel=1)
    await r.start("s")
    await asyncio.gather(*r._background_tasks)

    def other_loop():
        return asyncio.run(r.close())

    with pytest.raises(RuntimeError, match="different event loop"):
        await asyncio.to_thread(other_loop)
    await r.close()


async def test_task_factory_failure_during_close_allows_retry(monkeypatch):
    async def action(ctx):
        return SagaStepResult.Ok()

    r = runner("sequential", action)
    original = asyncio.create_task

    def broken(coro, *args, **kwargs):
        raise RuntimeError("factory failure")

    monkeypatch.setattr(asyncio, "create_task", broken)
    with pytest.raises(RuntimeError, match="factory failure"):
        await r.close()
    with pytest.raises(RuntimeError, match="closing or closed"):
        await r.start("s")
    monkeypatch.setattr(asyncio, "create_task", original)
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_shutdown_does_not_recancel_task_that_uncancels_itself(kind):
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def action(ctx):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            calls.append("cancel")
            asyncio.current_task().uncancel()
            cleaning.set()
            await release.wait()
            return SagaStepResult.Ok()

    r = runner(kind, action)
    await r.start("s")
    await asyncio.wait_for(entered.wait(), 1)
    first = asyncio.create_task(r.close(cancel=True))
    await asyncio.wait_for(cleaning.wait(), 1)
    second = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    release.set()
    await asyncio.gather(first, second)
    assert calls == ["cancel"]


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_child_task_inherits_reentrant_close_guard(kind):
    calls = []

    async def action(ctx):
        child = asyncio.create_task(r.close())
        with pytest.raises(RuntimeError, match="own runner"):
            await asyncio.wait_for(child, 1)
        calls.append(1)
        return SagaStepResult.Ok()

    r = runner(kind, action)
    saga_id = await r.start("s")
    await asyncio.wait_for(asyncio.gather(*r._background_tasks), 1)
    assert calls == [1]
    assert (await r._store.load(saga_id)).status is SagaStatus.COMPLETED
    await r.close()


async def test_store_child_task_inherits_close_guard():
    class Reentrant(InMemorySagaStore):
        async def create(self, record):
            child = asyncio.create_task(r.close())
            with pytest.raises(RuntimeError, match="own runner"):
                await asyncio.wait_for(child, 1)
            return await super().create(record)

    async def action(ctx):
        return SagaStepResult.Ok()

    r = runner("sequential", action, Reentrant())
    await r.start("s")
    await asyncio.gather(*r._background_tasks)
    await r.close()


async def test_graph_parallel_children_are_joined_before_close_returns():
    started = [asyncio.Event(), asyncio.Event()]
    cleaning = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    cancels = []

    class Child:
        def __init__(self, number):
            self.number = number

        async def execute(self, ctx):
            started[self.number].set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancels.append(self.number)
                cleaning[self.number].set()
                await release.wait()
                raise

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    group = OrchestratedStep(
        "group",
        Child(0),
        parallel=[OrchestratedStep("a", Child(0)), OrchestratedStep("b", Child(1))],
    )
    r = SagaOrchestrator()
    r.define("s", [group])
    await r.start("s")
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), 1)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in cleaning)), 1)
    second = asyncio.create_task(r.close(cancel=True))
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    await asyncio.sleep(0)
    assert not second.done()
    release.set()
    await asyncio.wait_for(second, 1)
    assert sorted(cancels) == [0, 1]
    assert not r._background_tasks


async def test_close_finishes_after_caller_cancels_owned_recovery():
    entered = asyncio.Event()

    async def action(ctx):
        entered.set()
        await asyncio.Event().wait()

    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s"))
    r = runner("sequential", action, store)
    recovery = asyncio.create_task(
        r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    )
    await asyncio.wait_for(entered.wait(), 1)
    close = asyncio.create_task(r.close(cancel=True))
    recovery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recovery
    await asyncio.wait_for(close, 1)
    assert (await store.load("id")).status is SagaStatus.RUNNING


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_close_is_join_not_success_of_background_execution(kind):
    class FailingLoad(InMemorySagaStore):
        async def load(self, saga_id):
            raise OSError("private")

    async def action(ctx):
        pytest.fail("unexpected action")

    store = FailingLoad()
    r = runner(kind, action, store)
    await r.start("s")
    # Background failures are logged by create_tracked_task; close only joins.
    await r.close()
    assert not r._background_tasks


async def test_unexpected_drain_cancellation_does_not_cancel_admission_and_can_retry():
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedStore(InMemorySagaStore):
        async def create(self, record):
            entered.set()
            await release.wait()
            return await super().create(record)

    async def action(ctx):
        return SagaStepResult.Ok()

    r = runner("sequential", action, PausedStore())
    starting = asyncio.create_task(r.start("s"))
    await asyncio.wait_for(entered.wait(), 1)
    closing = asyncio.create_task(r.close())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    r._lifecycle._drain_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert not starting.cancelled()
    retry = asyncio.create_task(r.close())
    await asyncio.sleep(0)
    assert not retry.done()
    release.set()
    await starting
    await asyncio.wait_for(retry, 1)
    assert not r._background_tasks
