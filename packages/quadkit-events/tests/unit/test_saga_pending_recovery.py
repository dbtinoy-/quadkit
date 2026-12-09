"""Manually recover only pristine sequential pending records under external fencing."""

# ruff: noqa: D103

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.store import InMemorySagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStatus, SagaStepRecord

pytestmark = pytest.mark.asyncio


def flags():
    return {"confirm_fenced": True, "confirm_compatible": True}


def saga_for(calls, entered=None, release=None):
    class Example(SagaBase):
        name = "example"

        @saga_step("first", max_retries=0)
        async def action(self, ctx):
            calls.append((ctx.saga_id, ctx.data["x"]))
            if entered is not None:
                entered.set()
                await release.wait()
            return SagaStepResult.Ok({"value": 42})

    return Example


async def test_recover_pristine_pending_and_refuse_second_attempt():
    calls = []
    store = InMemorySagaStore()
    assert await store.create(SagaRecord("id", "example", data={"x": 7}))
    manager = SagaManagerProtocol(store)
    manager.register(saga_for(calls))
    assert await manager.recover_pending("id", **flags()) is None
    record = await store.load("id")
    assert record.status is SagaStatus.COMPLETED
    assert record.steps["first"].output == {"value": 42}
    assert calls == [("id", 7)]
    with pytest.raises(EventStoreError, match="not pristine pending"):
        await manager.recover_pending("id", **flags())
    assert calls == [("id", 7)]


@pytest.mark.parametrize(
    "status",
    [
        SagaStatus.RUNNING,
        SagaStatus.COMPENSATING,
        SagaStatus.COMPENSATED,
        SagaStatus.COMPLETED,
        SagaStatus.FAILED,
    ],
)
async def test_nonpending_records_never_run(status):
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "example", status=status, data={"x": 1}))
    calls = []
    manager = SagaManagerProtocol(store)
    manager.register(saga_for(calls))
    with pytest.raises(EventStoreError, match="not pristine pending"):
        await manager.recover_pending("id", **flags())
    assert calls == []
    assert (await store.load("id")).status is status


@pytest.mark.parametrize(
    "corruption",
    ["steps", "error", "completed", "data", "identity", "name", "missing", "timestamp"],
)
async def test_corrupt_or_missing_pending_record_refused(corruption):
    store = InMemorySagaStore()
    record = SagaRecord("id", "example", data={"x": 1})
    if corruption == "steps":
        record.steps["a"] = SagaStepRecord("a")
    elif corruption == "error":
        record.error = "private"
    elif corruption == "completed":
        record.completed_at = record.created_at
    elif corruption == "data":
        record.data = []
    elif corruption == "identity":
        record.saga_id = "different"
    elif corruption == "name":
        record.saga_name = " "
    elif corruption == "timestamp":
        record.updated_at = None
    store.load = AsyncMock(return_value=None if corruption == "missing" else record)
    store.save = AsyncMock()
    manager = SagaManagerProtocol(store)
    calls = []
    manager.register(saga_for(calls))
    with pytest.raises(EventStoreError, match="not pristine pending") as error:
        await manager.recover_pending("id", **flags())
    assert "private" not in str(error.value)
    assert calls == []
    store.save.assert_not_awaited()


@pytest.mark.parametrize("bad", [False, None, 1, "true"])
async def test_explicit_confirmations_required_before_load(bad):
    manager = SagaManagerProtocol()
    manager._store.load = AsyncMock()
    with pytest.raises(ValueError, match="fencing"):
        await manager.recover_pending("id", confirm_fenced=bad, confirm_compatible=True)
    with pytest.raises(ValueError, match="provenance"):
        await manager.recover_pending("id", confirm_fenced=True, confirm_compatible=bad)
    manager._store.load.assert_not_awaited()


async def test_missing_factory_does_not_modify_pending():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "example", data={"x": 1}))
    manager = SagaManagerProtocol(store)
    with pytest.raises(EventStoreError, match="not registered"):
        await manager.recover_pending("id", **flags())
    assert (await store.load("id")).status is SagaStatus.PENDING


async def test_concurrent_recovery_and_start_on_same_manager_are_rejected():
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "example", data={"x": 1}))
    manager = SagaManagerProtocol(store)
    manager.register(saga_for(calls, entered, release))
    recovering = asyncio.create_task(manager.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(EventStoreError, match="active"):
        await manager.recover_pending("id", **flags())
    with pytest.raises(EventStoreError, match="active"):
        await manager.start("example", {"x": 1}, saga_id="id")
    release.set()
    await recovering
    assert calls == [("id", 1)]


async def test_active_start_blocks_recovery_and_cancelled_task_releases_reservation():
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    manager = SagaManagerProtocol()
    manager.register(saga_for(calls, entered, release))
    await manager.start("example", {"x": 1}, saga_id="id")
    with pytest.raises(EventStoreError, match="active"):
        await manager.recover_pending("id", **flags())
    task = next(iter(manager._background_tasks))
    task.cancel()  # before the coroutine starts
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert not manager._active_ids
    pending = asyncio.create_task(manager.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    release.set()
    await pending
    assert calls == [("id", 1)]


async def test_cancellation_during_recovery_leaves_running_not_recoverable():
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "example", data={"x": 1}))
    manager = SagaManagerProtocol(store)
    manager.register(saga_for(calls, entered, release))
    task = asyncio.create_task(manager.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager._active_ids
    assert (await store.load("id")).status is SagaStatus.RUNNING
    with pytest.raises(EventStoreError, match="not pristine pending"):
        await manager.recover_pending("id", **flags())
    assert calls == [("id", 1)]


async def test_inflight_admission_blocks_recovery_until_store_returns():
    entered, release = asyncio.Event(), asyncio.Event()

    class Blocked(InMemorySagaStore):
        async def create(self, record):
            await super().create(record)
            entered.set()
            await release.wait()
            return True

    manager = SagaManagerProtocol(Blocked())
    manager.register(saga_for([]))
    start = asyncio.create_task(manager.start("example", {"x": 1}, saga_id="id"))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(EventStoreError, match="active"):
        await manager.recover_pending("id", **flags())
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    assert (await manager.get("id")).status is SagaStatus.PENDING
    await manager.recover_pending("id", **flags())
    assert (await manager.get("id")).status is SagaStatus.COMPLETED


async def test_store_and_copy_errors_are_redacted_and_local_reservation_released():
    store = InMemorySagaStore()
    manager = SagaManagerProtocol(store)
    store.load = AsyncMock(side_effect=OSError("private secret"))
    with pytest.raises(EventStoreError, match="Could not load") as error:
        await manager.recover_pending("id", **flags())
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert not manager._active_ids

    class BadCopy:
        def __deepcopy__(self, memo):
            raise ValueError("private copy data")

    store.load.side_effect = None
    store.load.return_value = BadCopy()
    with pytest.raises(EventStoreError, match="Could not load") as error:
        await manager.recover_pending("id", **flags())
    assert "private" not in str(error.value)
    assert not manager._active_ids


async def test_bad_loaded_identity_on_background_run_is_not_executed():
    store = InMemorySagaStore()
    store.load = AsyncMock(
        return_value=SagaRecord("different", "example", data={"x": 1})
    )
    store.save = AsyncMock()
    manager = SagaManagerProtocol(store)
    calls = []
    definition = saga_for(calls)
    with pytest.raises(EventStoreError, match="identity"):
        await manager._run("id", definition)
    assert not calls
    store.save.assert_not_awaited()


async def test_recovery_setup_failure_marks_record_failed_without_actions():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "example", data={"x": 1}))

    class Bad(SagaBase):
        name = "example"

        def _get_steps(self):
            raise ValueError("private")

    manager = SagaManagerProtocol(store)
    manager.register(Bad)
    await manager.recover_pending("id", **flags())
    record = await store.load("id")
    assert record.status is SagaStatus.FAILED
    assert record.error == "Saga setup failed"
    assert not record.steps


async def test_recovery_pins_factory_before_running_state_save_yields():
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowStore(InMemorySagaStore):
        async def claim_pending(self, record):
            entered.set()
            await release.wait()
            return await super().claim_pending(record)

    store = SlowStore()
    await store.create(SagaRecord("id", "example", data={"x": 1}))
    first_calls, second_calls = [], []
    manager = SagaManagerProtocol(store)
    manager.register(saga_for(first_calls))
    running = asyncio.create_task(manager.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    manager.register(saga_for(second_calls))
    release.set()
    await running
    assert first_calls == [("id", 1)]
    assert second_calls == []
