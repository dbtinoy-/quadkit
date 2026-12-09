"""Both saga runners stop when conditional checkpoint ownership is uncertain."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaRecord,
    SagaStatus,
    SagaStepResult,
    SagaStore,
    abandon_interrupted,
    saga_step,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore, _SagaCheckpoint

pytestmark = pytest.mark.asyncio


def runner(kind, store, calls, entered=None, release=None):
    async def first(ctx):
        calls.append("first")
        if entered:
            entered.set()
            await release.wait()
        return SagaStepResult.Ok({"number": 1})

    async def second(ctx):
        calls.append("second")
        return SagaStepResult.Ok()

    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            def __init__(self):
                calls.append("setup")

            @saga_step("first", max_retries=0)
            async def a(self, ctx):
                return await first(ctx)

            @saga_step("second", max_retries=0)
            async def b(self, ctx):
                return await second(ctx)

        r = SagaManagerProtocol(store)
        r.register(Saga)
    else:

        class Action:
            def __init__(self, fn):
                self.fn = fn

            async def execute(self, ctx):
                return await self.fn(ctx)

            async def compensate(self, ctx):
                calls.append("compensate")
                return SagaStepResult.Ok()

        r = SagaOrchestrator(store)
        r.define(
            "s",
            [
                OrchestratedStep("a", Action(first), next_step="b"),
                OrchestratedStep("b", Action(second)),
            ],
        )
    return r


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("result", [False, None, 1, "yes"])
async def test_initial_checkpoint_rejected_before_setup_or_actions(kind, result):
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock(return_value=result)
    calls = []
    r = runner(kind, store, calls)
    await store.create(SagaRecord("id", "s", runner_kind=kind))
    with pytest.raises(EventStoreError, match="checkpoint"):
        await r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.RUNNING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_unsupported_checkpoint_store_fails_before_actions(kind):
    class Old(InMemorySagaStore):
        save_checkpoint = SagaStore.save_checkpoint

    store = Old()
    calls = []
    r = runner(kind, store, calls)
    await store.create(SagaRecord("id", "s", runner_kind=kind))
    with pytest.raises(EventStoreError, match="checkpoint failed"):
        await r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.RUNNING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_abandon_during_action_blocks_checkpoint_and_next_action(kind):
    store = InMemorySagaStore()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    r = runner(kind, store, calls, entered, release)
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 1)
    observed = await store.load(saga_id)
    # This false fencing attestation deliberately illustrates the boundary:
    # the first effect can happen but a stale checkpoint cannot replace FAILED.
    assert await abandon_interrupted(
        store, observed, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert calls == (["setup", "first"] if kind == "sequential" else ["first"])
    assert (await store.load(saga_id)).status is SagaStatus.FAILED
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_initial_checkpoint_commit_lost_ack_stops_before_setup(kind, mode):
    committed = asyncio.Event()

    class Lost(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            assert await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    store = Lost()
    await store.create(SagaRecord("id", "s", runner_kind=kind))
    calls = []
    r = runner(kind, store, calls)
    task = asyncio.create_task(
        r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    )
    await asyncio.wait_for(committed.wait(), 1)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(
            EventStoreError, match="checkpoint failed; outcome unknown"
        ) as exc:
            await task
        assert "private" not in str(exc.value)
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.RUNNING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_lost_checkpoint_after_first_action_does_not_run_second(kind):
    class LostSecond(InMemorySagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            result = await super().save_checkpoint(expected, updated)
            if self.count == 3:
                raise OSError("private")
            return result

    store = LostSecond()
    calls = []
    r = runner(kind, store, calls)
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    with pytest.raises(EventStoreError, match="checkpoint failed"):
        await task
    assert calls == (["setup", "first"] if kind == "sequential" else ["first"])
    record = await store.load(saga_id)
    assert record.status is SagaStatus.RUNNING
    assert len(record.steps) == 1
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("tamper", ["status", "data", "steps", "metadata", "missing"])
async def test_untrusted_post_claim_load_never_executes(kind, tamper):
    class Corrupt(InMemorySagaStore):
        n = 0

        async def load(self, saga_id):
            self.n += 1
            result = await super().load(saga_id)
            if self.n == 2:
                if tamper == "missing":
                    return None
                if tamper == "status":
                    result.status = SagaStatus.FAILED
                elif tamper == "data":
                    result.data["x"] = "changed"
                elif tamper == "steps":
                    from quadkit.events.sagas import SagaStepRecord

                    result.steps["x"] = SagaStepRecord("x")
                else:
                    result.runner_kind = (
                        "graph" if kind == "sequential" else "sequential"
                    )
            return result

    store = Corrupt()
    await store.create(SagaRecord("id", "s", data={"x": 1}, runner_kind=kind))
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    calls = []
    r = runner(kind, store, calls)
    with pytest.raises(EventStoreError, match="checkpoint baseline"):
        await r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    assert calls == []
    store.save_checkpoint.assert_not_awaited()
    await r.close()


async def test_checkpoint_writer_detaches_adapter_arguments():
    class Mutating(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            expected.data["x"] = "expected mutation"
            updated.data["x"] = "updated mutation"
            return result

    store = Mutating()
    record = SagaRecord("id", "s", status=SagaStatus.RUNNING, data={"x": 1})
    await store.create(record)
    checkpoint = _SagaCheckpoint(store, record)
    await checkpoint.save(record)
    await checkpoint.save(record)
    assert record.data == {"x": 1}
    assert (await store.load("id")).data == {"x": 1}


async def test_checkpoint_timestamp_overflow_fails_before_io():
    store = InMemorySagaStore()
    store.save_checkpoint = AsyncMock()
    record = SagaRecord(
        "id",
        "s",
        status=SagaStatus.RUNNING,
        updated_at=datetime.max.replace(tzinfo=UTC),
    )
    checkpoint = _SagaCheckpoint(store, deepcopy(record))
    with pytest.raises(EventStoreError, match="checkpoint failed"):
        await checkpoint.save(record)
    store.save_checkpoint.assert_not_awaited()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_non_json_output_stops_after_effect_before_next_action(kind):
    calls = []
    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            @saga_step("first", max_retries=0)
            async def a(self, ctx):
                calls.append("effect")
                return SagaStepResult.Ok({"invalid": object()})

            @saga_step("second", max_retries=0)
            async def b(self, ctx):
                calls.append("next")
                return SagaStepResult.Ok()

        r = SagaManagerProtocol()
        r.register(Saga)
    else:

        class Action:
            async def execute(self, ctx):
                calls.append("effect")
                return SagaStepResult.Ok({"invalid": object()})

            async def compensate(self, ctx):
                calls.append("compensation")
                return SagaStepResult.Ok()

        r = SagaOrchestrator()
        r.define("s", [OrchestratedStep("first", Action())])
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    with pytest.raises(EventStoreError, match="checkpoint failed"):
        await task
    assert calls == ["effect"]
    assert (await r._store.load(saga_id)).status is SagaStatus.RUNNING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("phase", ["claim", "load", "checkpoint"])
async def test_suppressed_adapter_cancellation_does_not_start_action(kind, phase):
    entered = asyncio.Event()

    class Swallow(InMemorySagaStore):
        loads = 0

        async def wait_cancel(self):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass

        async def claim_pending(self, expected):
            result = await super().claim_pending(expected)
            if phase == "claim":
                await self.wait_cancel()
            return result

        async def load(self, saga_id):
            result = await super().load(saga_id)
            self.loads += 1
            if phase == "load" and self.loads == 2:
                await self.wait_cancel()
            return result

        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            if phase == "checkpoint":
                await self.wait_cancel()
            return result

    store = Swallow()
    await store.create(SagaRecord("id", "s", runner_kind=kind))
    calls = []
    r = runner(kind, store, calls)
    task = asyncio.create_task(
        r.recover_pending("id", confirm_fenced=True, confirm_compatible=True)
    )
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.RUNNING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("outcome", ["return", "raise"])
async def test_swallowed_action_cancellation_cannot_start_next_or_retry(kind, outcome):
    entered = asyncio.Event()
    calls = []

    async def action(ctx):
        calls.append("effect")
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if outcome == "raise":
                raise OSError("private") from None
            return SagaStepResult.Ok()

    if kind == "sequential":

        class Saga(SagaBase):
            name = "s"

            @saga_step("first", max_retries=3, retry_delay=0)
            async def a(self, ctx):
                return await action(ctx)

            @saga_step("second", max_retries=0)
            async def b(self, ctx):
                calls.append("second")
                return SagaStepResult.Ok()

        r = SagaManagerProtocol()
        r.register(Saga)
    else:

        class Action:
            async def execute(self, ctx):
                return await action(ctx)

            async def compensate(self, ctx):
                calls.append("compensate")
                return SagaStepResult.Ok()

        r = SagaOrchestrator()
        r.define("s", [OrchestratedStep("first", Action())])
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["effect"]
    assert (await r._store.load(saga_id)).status is SagaStatus.RUNNING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_suppressed_cancellation_after_committed_step_checkpoint_stops_next(kind):
    entered = asyncio.Event()

    class Swallow(InMemorySagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            result = await super().save_checkpoint(expected, updated)
            if self.count == 3:
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass
            return result

    store = Swallow()
    calls = []
    r = runner(kind, store, calls)
    saga_id = await r.start("s")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == (["setup", "first"] if kind == "sequential" else ["first"])
    record = await store.load(saga_id)
    assert record.status is SagaStatus.RUNNING
    assert len(record.steps) == 1
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_suppressed_admission_cancellation_does_not_launch_background(kind):
    entered = asyncio.Event()

    class Swallow(InMemorySagaStore):
        async def create(self, record):
            result = await super().create(record)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
            return result

    store = Swallow()
    calls = []
    r = runner(kind, store, calls)
    start = asyncio.create_task(r.start("s"))
    await asyncio.wait_for(entered.wait(), 1)
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    assert calls == []
    assert not r._background_tasks
    records = await store.list_by_name("s")
    assert len(records) == 1
    assert records[0].status is SagaStatus.PENDING
    await r.close()
