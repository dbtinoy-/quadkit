"""Atomic pending claims must precede sequential saga actions."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.store import InMemorySagaStore, SagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStatus

pytestmark = pytest.mark.asyncio


def flags():
    return {"confirm_fenced": True, "confirm_compatible": True}


def make_saga(calls):
    class Example(SagaBase):
        name = "s"

        @saga_step("step", max_retries=0)
        async def run(self, ctx):
            calls.append(ctx.data["x"])
            return SagaStepResult.Ok()

    return Example


async def test_memory_claim_compares_whole_snapshot_and_is_single_winner():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", data={"x": [1]}))
    expected = await store.load("id")
    stale = deepcopy(expected)
    stale.data["x"].append(2)
    assert not await store.claim_pending(stale)
    assert (await store.load("id")).status is SagaStatus.PENDING
    results = await asyncio.gather(*(store.claim_pending(expected) for _ in range(20)))
    assert results.count(True) == 1
    assert results.count(False) == 19
    assert expected.status is SagaStatus.PENDING
    assert (await store.load("id")).status is SagaStatus.RUNNING


@pytest.mark.parametrize("result", [None, 1, "yes", False])
async def test_bad_claim_ack_never_runs_actions(result):
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", data={"x": 1}))
    store.claim_pending = AsyncMock(return_value=result)
    manager = SagaManagerProtocol(store)
    calls = []
    manager.register(make_saga(calls))
    with pytest.raises(EventStoreError, match="claim"):
        await manager.recover_pending("id", **flags())
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.PENDING


async def test_claim_can_commit_before_error_and_must_not_run_actions():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", data={"x": 1}))
    original = store.claim_pending

    async def lost(record):
        assert await original(record)
        raise OSError("private secret")

    store.claim_pending = lost
    manager = SagaManagerProtocol(store)
    calls = []
    manager.register(make_saga(calls))
    with pytest.raises(EventStoreError, match="outcome unknown") as error:
        await manager.recover_pending("id", **flags())
    assert "private" not in str(error.value)
    assert calls == []
    assert (await store.load("id")).status is SagaStatus.RUNNING


async def test_old_custom_store_without_claim_fails_closed():
    class OldStore(SagaStore):
        async def load(self, saga_id):
            return SagaRecord(saga_id, "s", data={"x": 1})

    manager = SagaManagerProtocol(OldStore())
    calls = []
    manager.register(make_saga(calls))
    with pytest.raises(EventStoreError, match="claim failed"):
        await manager.recover_pending("id", **flags())
    assert calls == []


@pytest.mark.parametrize("status", [True, None, "false"])
async def test_sql_claim_requires_known_idle_transaction_manager(status):
    db = MagicMock()
    db.transaction_manager.in_transaction = status
    db.execute = AsyncMock()
    store = SqlSagaStore(db)
    with pytest.raises(EventStoreError, match="idle transaction"):
        await store.claim_pending(SagaRecord("id", "s"))
    db.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "ack",
    [
        None,
        QueryResult(rows=[], row_count=2, execution_time=0, success=True),
        QueryResult(rows=[], row_count=1, execution_time=0, success=False),
        QueryResult(rows=[], row_count=True, execution_time=0, success=True),
    ],
)
async def test_sql_bad_ack_fails_closed(ack):
    db = MagicMock()
    db.database_type = "sqlite"
    db.transaction_manager.in_transaction = False
    db.execute = AsyncMock(return_value=ack)
    with pytest.raises(EventStoreError):
        await SqlSagaStore(db).claim_pending(SagaRecord("id", "s"))


async def test_start_and_recovery_both_use_atomic_claim():
    store = InMemorySagaStore()
    store.claim_pending = AsyncMock(wraps=store.claim_pending)
    manager = SagaManagerProtocol(store)
    calls = []
    manager.register(make_saga(calls))
    await manager.start("s", {"x": 1}, saga_id="start")
    await asyncio.gather(*manager._background_tasks)
    await store.create(SagaRecord("recover", "s", data={"x": 2}))
    await manager.recover_pending("recover", **flags())
    assert calls == [1, 2]
    assert store.claim_pending.await_count == 2
