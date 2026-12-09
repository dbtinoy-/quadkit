"""Graph pending admission and manually fenced recovery."""

# ruff: noqa: D103

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore, SagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStatus, SagaStepRecord

pytestmark = pytest.mark.asyncio


def flags():
    return {"confirm_fenced": True, "confirm_compatible": True}


def make_runner(store, calls, entered=None, release=None):
    class Action:
        async def execute(self, ctx):
            calls.append(ctx.data.get("x"))
            if entered is not None:
                entered.set()
                await release.wait()
            return SagaStepResult.Ok({"ran": True})

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    runner = SagaOrchestrator(store)
    runner.define("s", [OrchestratedStep("step", Action())])
    return runner


async def test_graph_pending_recovery_runs_once_and_refuses_terminal():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", data={"x": 1}))
    calls = []
    runner = make_runner(store, calls)
    await runner.recover_pending("id", **flags())
    saved = await store.load("id")
    assert saved.status is SagaStatus.COMPLETED
    assert saved.steps["step"].output == {"ran": True}
    with pytest.raises(EventStoreError, match="not pristine"):
        await runner.recover_pending("id", **flags())
    assert calls == [1]
    await runner.close()


@pytest.mark.parametrize(
    "state",
    [
        SagaStatus.RUNNING,
        SagaStatus.COMPENSATING,
        SagaStatus.COMPLETED,
        SagaStatus.COMPENSATED,
        SagaStatus.FAILED,
    ],
)
async def test_graph_nonpending_state_is_not_reexecuted(state):
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", status=state))
    calls = []
    runner = make_runner(store, calls)
    with pytest.raises(EventStoreError, match="not pristine"):
        await runner.recover_pending("id", **flags())
    assert calls == []
    assert (await store.load("id")).status is state


@pytest.mark.parametrize(
    "variant", ["step", "error", "completed", "identity", "missing"]
)
async def test_bad_pending_records_refused(variant):
    store = InMemorySagaStore()
    record = SagaRecord("id", "s")
    if variant == "step":
        record.steps["step"] = SagaStepRecord("step")
    elif variant == "error":
        record.error = "private"
    elif variant == "completed":
        record.completed_at = record.created_at
    elif variant == "identity":
        record.saga_id = "different"
    store.load = AsyncMock(return_value=None if variant == "missing" else record)
    store.claim_pending = AsyncMock()
    runner = make_runner(store, [])
    with pytest.raises(EventStoreError, match="not pristine") as exc:
        await runner.recover_pending("id", **flags())
    assert "private" not in str(exc.value)
    store.claim_pending.assert_not_awaited()


@pytest.mark.parametrize("bad", [False, None, 1, "yes"])
async def test_confirmation_validation_precedes_io(bad):
    store = InMemorySagaStore()
    store.load = AsyncMock()
    runner = make_runner(store, [])
    with pytest.raises(ValueError, match="fencing"):
        await runner.recover_pending("id", confirm_fenced=bad, confirm_compatible=True)
    with pytest.raises(ValueError, match="provenance"):
        await runner.recover_pending("id", confirm_fenced=True, confirm_compatible=bad)
    store.load.assert_not_awaited()


@pytest.mark.parametrize("bad", [None, False, 1, "yes"])
async def test_invalid_or_rejected_claim_never_runs_action(bad):
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s"))
    store.claim_pending = AsyncMock(return_value=bad)
    calls = []
    runner = make_runner(store, calls)
    with pytest.raises(EventStoreError, match="claim"):
        await runner.recover_pending("id", **flags())
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.PENDING


async def test_graph_claim_commit_before_error_never_runs_action():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s"))
    original = store.claim_pending

    async def lost(record):
        assert await original(record)
        raise OSError("private secret")

    store.claim_pending = lost
    calls = []
    runner = make_runner(store, calls)
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await runner.recover_pending("id", **flags())
    assert "private" not in str(exc.value)
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.RUNNING


async def test_graph_recovery_rejects_concurrent_same_manager_and_close_drains():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s"))
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    runner = make_runner(store, calls, entered, release)
    task = asyncio.create_task(runner.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(EventStoreError, match="active"):
        await runner.recover_pending("id", **flags())
    closing = asyncio.create_task(runner.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await asyncio.gather(task, closing)
    with pytest.raises(RuntimeError, match="closing or closed"):
        await runner.recover_pending("id", **flags())
    assert calls == [None]


async def test_graph_recovery_pins_plan_during_claim():
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedStore(InMemorySagaStore):
        async def claim_pending(self, record):
            entered.set()
            await release.wait()
            return await super().claim_pending(record)

    store = DelayedStore()
    await store.create(SagaRecord("id", "s"))
    first, second = [], []
    runner = make_runner(store, first)
    task = asyncio.create_task(runner.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    new = make_runner(store, second)
    runner.define("s", [OrchestratedStep("new", new._definitions["s"]["step"].action)])
    release.set()
    await task
    assert first == [None]
    assert second == []


async def test_graph_start_requires_claim_capability():
    class OldStore(SagaStore):
        async def create(self, record):
            self.record = record
            return True

        async def load(self, saga_id):
            return self.record

    store = OldStore()
    calls = []
    runner = make_runner(store, calls)
    await runner.start("s")
    task = next(iter(runner._background_tasks))
    with pytest.raises(EventStoreError, match="claim failed"):
        await task
    assert calls == []


async def test_graph_background_rejects_wrong_identity_before_claim(monkeypatch):
    store = InMemorySagaStore()
    runner = make_runner(store, [])
    record = SagaRecord("bad", "other")
    store.load = AsyncMock(return_value=record)
    store.claim_pending = AsyncMock()
    with pytest.raises(EventStoreError, match="identity"):
        await runner._execute("id", "s", runner._definitions["s"])
    store.claim_pending.assert_not_awaited()


async def test_graph_start_and_recovery_both_claim():
    store = InMemorySagaStore()
    store.claim_pending = AsyncMock(wraps=store.claim_pending)
    calls = []
    runner = make_runner(store, calls)
    await runner.start("s", {"x": 1})
    await asyncio.gather(*runner._background_tasks)
    await store.create(SagaRecord("recover", "s", data={"x": 2}))
    await runner.recover_pending("recover", **flags())
    assert calls == [1, 2]
    assert store.claim_pending.await_count == 2
    await runner.close()


async def test_graph_cancellation_after_claim_commits_does_not_execute():
    committed = asyncio.Event()

    class LostClaim(InMemorySagaStore):
        async def claim_pending(self, record):
            result = await super().claim_pending(record)
            committed.set()
            await asyncio.Event().wait()
            return result

    store = LostClaim()
    await store.create(SagaRecord("id", "s"))
    calls = []
    runner = make_runner(store, calls)
    recovery = asyncio.create_task(runner.recover_pending("id", **flags()))
    await asyncio.wait_for(committed.wait(), 1)
    recovery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recovery
    assert (await store.load("id")).status is SagaStatus.RUNNING
    assert calls == []
    with pytest.raises(EventStoreError, match="not pristine"):
        await runner.recover_pending("id", **flags())
    await runner.close()


async def test_graph_missing_definition_never_claims():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "other"))
    store.claim_pending = AsyncMock()
    runner = make_runner(store, [])
    with pytest.raises(EventStoreError, match="definition"):
        await runner.recover_pending("id", **flags())
    store.claim_pending.assert_not_awaited()
    await runner.close()


async def test_graph_start_task_factory_failure_releases_reservation(monkeypatch):
    store = InMemorySagaStore()
    runner = make_runner(store, [])

    def fail(*args, **kwargs):
        raise RuntimeError("factory failed")

    monkeypatch.setattr("quadkit.events.sagas.orchestrator.create_tracked_task", fail)
    monkeypatch.setattr("quadkit.events.sagas.orchestrator.uuid4", lambda: "id")
    with pytest.raises(RuntimeError, match="factory failed"):
        await runner.start("s")
    assert (await store.load("id")).status is SagaStatus.PENDING
    assert "id" not in runner._active_ids
    await runner.recover_pending("id", **flags())
    assert (await store.load("id")).status is SagaStatus.COMPLETED
    await runner.close()


async def test_local_id_reservation_blocks_recovery_during_graph_admission(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedCreate(InMemorySagaStore):
        async def create(self, record):
            result = await super().create(record)
            entered.set()
            await release.wait()
            return result

    store = DelayedCreate()
    calls = []
    runner = make_runner(store, calls)
    monkeypatch.setattr("quadkit.events.sagas.orchestrator.uuid4", lambda: "id")
    start = asyncio.create_task(runner.start("s"))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(EventStoreError, match="active"):
        await runner.recover_pending("id", **flags())
    with pytest.raises(EventStoreError, match="active"):
        await runner.start("s")
    release.set()
    await start
    await runner.close()
    assert calls == [None]
