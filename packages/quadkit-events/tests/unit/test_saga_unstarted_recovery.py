"""Operator-attested recovery of exact RUNNING/no-step snapshots."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import datetime

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepResult,
    saga_step,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio
FLAGS = {"confirm_fenced": True, "confirm_compatible": True, "confirm_reconciled": True}


async def observed(store, kind="sequential", version="v1"):
    record = SagaRecord(
        "id", "s", data={"input": [1]}, runner_kind=kind, definition_version=version
    )
    assert await store.create(record)
    assert await store.claim_pending(record)
    return await store.load("id")


def runner(kind, store, calls, wait=None, version="v1"):
    async def run(ctx):
        calls.append((ctx.saga_id, deepcopy(ctx.data)))
        if wait:
            wait[0].set()
            await wait[1].wait()
        return SagaStepResult.Ok({"ok": True})

    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            @saga_step("one", max_retries=0)
            async def first(self, ctx):
                return await run(ctx)

        r = SagaManagerProtocol(store)
        r.register(Saga, version=version)
    else:

        class Action:
            async def execute(self, ctx):
                return await run(ctx)

            async def compensate(self, ctx):
                return SagaStepResult.Ok()

        r = SagaOrchestrator(store)
        r.define("s", [OrchestratedStep("one", Action())], version=version)
    return r


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_recovery_completes_from_observed_snapshot(kind):
    store = InMemorySagaStore()
    snapshot = await observed(store, kind)
    calls = []
    r = runner(kind, store, calls)
    await r.recover_unstarted(snapshot, **FLAGS)
    result = await store.load("id")
    assert result.status is SagaStatus.COMPLETED
    assert calls == [("id", {"input": [1]})]
    assert snapshot.status is SagaStatus.RUNNING
    assert snapshot.steps == {}
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_unstarted(snapshot, **FLAGS)
    assert len(calls) == 1
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, 1, None])
async def test_exact_operator_attestations_required(kind, flag, bad):
    store = InMemorySagaStore()
    snapshot = await observed(store, kind)
    calls = []
    r = runner(kind, store, calls)
    flags = FLAGS | {flag: bad}
    with pytest.raises(ValueError, match="confirmed"):
        await r.recover_unstarted(snapshot, **flags)
    assert await store.load("id") == snapshot
    assert not calls
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize(
    "defect",
    [
        "pending",
        "compensating",
        "terminal",
        "step",
        "error",
        "completed_at",
        "data",
        "timestamp",
        "identity",
        "wrong_kind",
        "wrong_version",
        "no_factory",
    ],
)
async def test_unsafe_snapshot_or_definition_refused(kind, defect):
    store = InMemorySagaStore()
    snapshot = await observed(store, kind)
    if defect == "pending":
        snapshot.status = SagaStatus.PENDING
    elif defect == "compensating":
        snapshot.status = SagaStatus.COMPENSATING
    elif defect == "terminal":
        snapshot.status = SagaStatus.COMPLETED
    elif defect == "step":
        snapshot.steps["one"] = SagaStepRecord("one")
    elif defect == "error":
        snapshot.error = "failure"
    elif defect == "completed_at":
        snapshot.completed_at = datetime.now()
    elif defect == "data":
        snapshot.data["bad"] = object()
    elif defect == "timestamp":
        snapshot.updated_at = "invalid"
    elif defect == "identity":
        snapshot.saga_id = " "
    elif defect == "wrong_kind":
        snapshot.runner_kind = "graph" if kind == "sequential" else "sequential"
    elif defect == "wrong_version":
        snapshot.definition_version = "v2"
    calls = []
    r = runner(kind, store, calls)
    if defect == "no_factory":
        if kind == "sequential":
            r._factories.clear()
        else:
            r._definitions.clear()
    before = await store.load("id")
    with pytest.raises(EventStoreError):
        await r.recover_unstarted(snapshot, **FLAGS)
    assert await store.load("id") == before
    assert not calls
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_two_cooperating_recoveries_of_same_snapshot_only_one_runs(kind):
    store = InMemorySagaStore()
    snapshot = await observed(store, kind)
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    one = runner(kind, store, calls, (entered, release))
    two = runner(kind, store, calls)
    task = asyncio.create_task(one.recover_unstarted(snapshot, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await two.recover_unstarted(snapshot, **FLAGS)
    release.set()
    await task
    assert len(calls) == 1
    await one.close()
    await two.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("mode", ["raise", "cancel", "invalid"])
async def test_unknown_recovery_checkpoint_never_calls_setup_or_action(kind, mode):
    entered = asyncio.Event()

    class Lost(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            entered.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            if mode == "raise":
                raise OSError("private")
            return 1

    store = Lost()
    snapshot = await observed(store, kind)
    calls = []
    r = runner(kind, store, calls)
    if kind == "sequential":
        factory = r._factories["s"]

        class Spy(factory):
            def __init__(self):
                calls.append("setup")
                super().__init__()

        r.register(Spy, version="v1")
    task = asyncio.create_task(r.recover_unstarted(snapshot, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError) as exc:
            await task
        assert "private" not in str(exc.value)
    assert not calls
    saved = await store.load("id")
    assert saved.status is SagaStatus.RUNNING
    assert not saved.steps
    assert saved.updated_at != snapshot.updated_at
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_recovery_snapshot_detached_and_definition_pinned_across_checkpoint(kind):
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    store = Paused()
    snapshot = await observed(store, kind)
    calls, replacements = [], []
    r = runner(kind, store, calls)
    task = asyncio.create_task(r.recover_unstarted(snapshot, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    snapshot.data["input"].append(999)
    replacement = runner(kind, store, replacements)
    if kind == "sequential":
        r.register(replacement._factories["s"], version="v1")
    else:
        r._definitions["s"] = replacement._definitions["s"]
    release.set()
    await task
    assert calls == [("id", {"input": [1]})]
    assert replacements == []
    await r.close()
    await replacement.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_legacy_unversioned_snapshot_still_requires_operator_attestation(kind):
    store = InMemorySagaStore()
    snapshot = await observed(store, None, None)
    calls = []
    r = runner(kind, store, calls)
    await r.recover_unstarted(snapshot, **FLAGS)
    assert len(calls) == 1
    final = await store.load("id")
    assert final.runner_kind is None
    assert final.definition_version is None
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_active_reservation_and_close_wait_for_caller_owned_recovery(kind):
    store = InMemorySagaStore()
    snapshot = await observed(store, kind)
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    r = runner(kind, store, calls, (entered, release))
    task = asyncio.create_task(r.recover_unstarted(snapshot, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await r.recover_unstarted(snapshot, **FLAGS)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not task.done()
    assert not closing.done()
    with pytest.raises(RuntimeError, match="closing"):
        await r.recover_unstarted(snapshot, **FLAGS)
    release.set()
    await asyncio.wait_for(task, 2)
    await asyncio.wait_for(closing, 2)
    assert len(calls) == 1


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_changed_unstarted_snapshot_refuses_recovery(kind):
    store = InMemorySagaStore()
    snapshot = await observed(store, kind)
    changed = await store.load("id")
    changed.data["input"].append(2)
    await store.save(changed)
    calls = []
    r = runner(kind, store, calls)
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_unstarted(snapshot, **FLAGS)
    assert not calls
    assert (await store.load("id")).data == {"input": [1, 2]}
    await r.close()


async def test_fresh_snapshot_and_false_fencing_can_repeat_sequential_setup():
    committed, release = asyncio.Event(), asyncio.Event()

    class Delayed(InMemorySagaStore):
        calls = 0

        async def save_checkpoint(self, expected, updated):
            self.calls += 1
            result = await super().save_checkpoint(expected, updated)
            if self.calls == 1:
                committed.set()
                await release.wait()
            return result

    store = Delayed()
    first_snapshot = await observed(store)
    effects = []

    class Saga(SagaBase):
        name = "s"

        def __init__(self):
            effects.append("setup")
            super().__init__()

        @saga_step("one", max_retries=0)
        async def run(self, ctx):
            effects.append("action")
            return SagaStepResult.Ok()

    one, two = SagaManagerProtocol(store), SagaManagerProtocol(store)
    one.register(Saga, version="v1")
    two.register(Saga, version="v1")
    first = asyncio.create_task(one.recover_unstarted(first_snapshot, **FLAGS))
    await asyncio.wait_for(committed.wait(), 2)
    # This second operator falsely claims the first attempt is fenced.
    fresh = await store.load("id")
    assert fresh.steps == {}
    await two.recover_unstarted(fresh, **FLAGS)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await first
    assert effects == ["setup", "action", "setup"]
    await one.close()
    await two.close()
