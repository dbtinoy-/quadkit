"""Admission is insert-only, snapshotting, and must precede background work."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.store import InMemorySagaStore
from quadkit.events.sagas.types import SagaRecord


def result(count=0, success=True, rows=None):
    return QueryResult(
        rows=[] if rows is None else rows,
        row_count=count,
        execution_time=0,
        success=success,
    )


@pytest.mark.asyncio
async def test_simultaneous_duplicate_ids_admit_only_one_execution():
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    class Saga(SagaBase):
        name = "order"

        @saga_step("run")
        async def run(self, ctx):
            calls.append(ctx.data["nested"][:])
            entered.set()
            await release.wait()
            return SagaStepResult.Ok()

    manager = SagaManagerProtocol()
    manager.register(Saga)
    data = {"nested": [1]}
    assert await manager.start("order", data, saga_id="same") == "same"
    data["nested"].append(2)
    await entered.wait()
    with pytest.raises(EventStoreError, match="already exists"):
        await manager.start("order", {"nested": [99]}, saga_id="same")
    release.set()
    await asyncio.gather(*manager._background_tasks)
    assert calls == [[1]]
    assert (await manager.get("same")).data == {"nested": [1]}


@pytest.mark.asyncio
async def test_in_memory_create_is_insert_only_and_snapshots():
    store = InMemorySagaStore()
    original = SagaRecord("same", "order", data={"x": [1]})
    assert await store.create(original) is True
    assert await store.create(SagaRecord("same", "order", data={"x": [2]})) is False
    original.data["x"].append(3)
    assert (await store.load("same")).data == {"x": [1]}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, 1, "yes"])
async def test_invalid_creation_ack_does_not_launch_task(bad):
    store = InMemorySagaStore()
    store.create = AsyncMock(return_value=bad)
    manager = SagaManagerProtocol(store)

    class Saga(SagaBase):
        name = "order"

    manager.register(Saga)
    with pytest.raises(EventStoreError, match="acknowledgement"):
        await manager.start("order")
    assert not manager._background_tasks


@pytest.mark.asyncio
async def test_task_creation_failure_leaves_pending_record_and_closes_coroutine(
    monkeypatch,
):
    manager = SagaManagerProtocol()

    class Saga(SagaBase):
        name = "order"

    manager.register(Saga)
    seen = []

    def fail(coro, *_args, **_kwargs):
        seen.append(coro)
        raise RuntimeError("task factory failed")

    monkeypatch.setattr("quadkit.events.sagas.manager.create_tracked_task", fail)
    with pytest.raises(RuntimeError, match="task factory failed"):
        await manager.start("order", saga_id="id")
    assert seen[0].cr_frame is None
    assert (await manager.get("id")).status.value == "pending"


@pytest.mark.asyncio
async def test_orchestrator_rejects_invalid_create_ack_without_starting():
    store = InMemorySagaStore()
    store.create = AsyncMock(return_value=None)
    orchestrator = SagaOrchestrator(store)
    orchestrator.define("order", [OrchestratedStep("step", MagicMock())])
    with pytest.raises(EventStoreError, match="acknowledgement"):
        await orchestrator.start("order")
    assert not orchestrator._background_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ack",
    [None, result(0), result(2), result(1, False), result(True), result(1, rows=[{}])],
)
async def test_invalid_save_ack_does_not_change_timestamp(ack):
    db = MagicMock()
    db.execute = AsyncMock(return_value=ack)
    record = SagaRecord("id", "order")
    old = record.updated_at
    with pytest.raises(EventStoreError):
        await SqlSagaStore(db).save(record)
    assert record.updated_at == old


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ack", [None, result(success=False), result(1), result(0, rows=[{}])]
)
async def test_bad_read_result_is_not_treated_as_missing(ack):
    db = MagicMock()
    db.execute_query = AsyncMock(return_value=ack)
    with pytest.raises(EventStoreError):
        await SqlSagaStore(db).load("id")


@pytest.mark.asyncio
async def test_corrupt_row_is_redacted():
    db = MagicMock()
    db.execute_query = AsyncMock(
        return_value=result(1, rows=[{"data": "private payload"}])
    )
    with pytest.raises(EventStoreError) as exc:
        await SqlSagaStore(db).load("id")
    assert "private payload" not in str(exc.value)
    assert exc.value.__suppress_context__


@pytest.mark.asyncio
async def test_postgres_placeholder_mapping_and_atomic_insert():
    db = MagicMock()
    db.database_type = "postgresql"
    db.execute = AsyncMock(return_value=result(1))
    store = SqlSagaStore(db)
    assert await store.create(SagaRecord("id", "order"))
    sql, params = db.execute.await_args.args
    assert "$1" in sql
    assert "$9" in sql
    assert "?" not in sql
    assert "ON CONFLICT (saga_id) DO NOTHING" in sql
    assert params[:3] == ["id", "order", "pending"]


@pytest.mark.asyncio
async def test_cancellation_after_store_effect_leaves_pending_without_background():
    entered = asyncio.Event()

    class AmbiguousStore(InMemorySagaStore):
        async def create(self, record):
            await super().create(record)
            entered.set()
            await asyncio.Event().wait()
            return True

    manager = SagaManagerProtocol(AmbiguousStore())

    class Saga(SagaBase):
        name = "order"

    manager.register(Saga)
    pending = asyncio.create_task(manager.start("order", saga_id="id"))
    await entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not manager._background_tasks
    assert (await manager.get("id")).status.value == "pending"


@pytest.mark.asyncio
async def test_registered_saga_is_pinned_before_store_await():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class SlowStore(InMemorySagaStore):
        async def create(self, record):
            entered.set()
            await release.wait()
            return await super().create(record)

    class First(SagaBase):
        name = "order"

        @saga_step("one")
        async def run(self, ctx):
            calls.append("first")
            return SagaStepResult.Ok()

    class Second(SagaBase):
        name = "order"

        @saga_step("one")
        async def run(self, ctx):
            calls.append("second")
            return SagaStepResult.Ok()

    manager = SagaManagerProtocol(SlowStore())
    manager.register(First)
    start = asyncio.create_task(manager.start("order", saga_id="id"))
    await entered.wait()
    manager.register(Second)
    release.set()
    await start
    await asyncio.gather(*manager._background_tasks)
    assert calls == ["first"]


@pytest.mark.asyncio
async def test_unsupported_sql_dialect_fails_before_initialization_write():
    db = MagicMock()
    db.database_type = "mysql"
    db.execute = AsyncMock()
    with pytest.raises(EventStoreError, match="Unsupported"):
        await SqlSagaStore(db).initialize()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [None, result(2), result(0, False), result(True)])
async def test_invalid_create_and_delete_ack_fail_closed(ack):
    db = MagicMock()
    db.execute = AsyncMock(return_value=ack)
    store = SqlSagaStore(db)
    record = SagaRecord("id", "order")
    old = record.updated_at
    with pytest.raises(EventStoreError):
        await store.create(record)
    assert record.updated_at == old
    with pytest.raises(EventStoreError):
        await store.delete("id")


@pytest.mark.asyncio
async def test_initialization_failure_stops_ddl_sequence():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[result(), result(success=False), result()])
    with pytest.raises(EventStoreError):
        await SqlSagaStore(db).initialize()
    assert db.execute.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["", " ", 1, "a" * 256])
async def test_invalid_identity_rejected_before_create(identity):
    store = InMemorySagaStore()
    store.create = AsyncMock()
    manager = SagaManagerProtocol(store)

    class Saga(SagaBase):
        name = "order"

    manager.register(Saga)
    with pytest.raises(ValueError, match="saga_id"):
        await manager.start("order", saga_id=identity)
    store.create.assert_not_awaited()
