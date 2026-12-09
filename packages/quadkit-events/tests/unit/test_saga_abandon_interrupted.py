"""Manual abandonment is a guarded state transition, not execution recovery."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import abandon_interrupted
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.store import InMemorySagaStore, SagaStore
from quadkit.events.sagas.types import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
)

pytestmark = pytest.mark.asyncio


def flags():
    return {"confirm_fenced": True, "confirm_reconciled": True}


def record(status=SagaStatus.RUNNING):
    return SagaRecord(
        "id",
        "s",
        status=status,
        data={"number": 1},
        steps={
            "first": SagaStepRecord(
                "first", status=SagaStepStatus.COMPLETED, output={"x": 1}
            )
        },
        error="prior error",
    )


@pytest.mark.parametrize("status", [SagaStatus.RUNNING, SagaStatus.COMPENSATING])
async def test_abandon_preserves_evidence_and_only_wins_once(status):
    store = InMemorySagaStore()
    await store.create(record(status))
    expected = await store.load("id")
    results = await asyncio.gather(
        *(abandon_interrupted(store, expected, **flags()) for _ in range(12))
    )
    assert results.count(True) == 1
    assert results.count(False) == 11
    actual = await store.load("id")
    assert actual.status is SagaStatus.FAILED
    assert actual.completed_at is not None
    assert actual.data == expected.data
    assert actual.steps == expected.steps
    assert actual.error == expected.error
    assert expected.status is status


@pytest.mark.parametrize("wrong", [False, None, 1, "true"])
async def test_confirmations_require_true_before_store_access(wrong):
    store = InMemorySagaStore()
    store.mark_interrupted_failed = AsyncMock()
    with pytest.raises(ValueError, match="fencing and effect reconciliation"):
        await abandon_interrupted(
            store, record(), confirm_fenced=wrong, confirm_reconciled=True
        )
    with pytest.raises(ValueError, match="fencing and effect reconciliation"):
        await abandon_interrupted(
            store, record(), confirm_fenced=True, confirm_reconciled=wrong
        )
    store.mark_interrupted_failed.assert_not_awaited()


@pytest.mark.parametrize(
    "status",
    [
        SagaStatus.PENDING,
        SagaStatus.COMPLETED,
        SagaStatus.COMPENSATED,
        SagaStatus.FAILED,
    ],
)
async def test_refuses_other_statuses(status):
    store = InMemorySagaStore()
    store.mark_interrupted_failed = AsyncMock()
    with pytest.raises(EventStoreError, match="Invalid interrupted"):
        await abandon_interrupted(store, record(status), **flags())
    store.mark_interrupted_failed.assert_not_awaited()


@pytest.mark.parametrize(
    "mutation", ["id", "step", "attempt", "output", "completed", "data", "status"]
)
async def test_malformed_snapshot_refused(mutation):
    expected = record()
    if mutation == "id":
        expected.saga_id = ""
    elif mutation == "step":
        expected.steps["first"].step_name = "other"
    elif mutation == "attempt":
        expected.steps["first"].attempts = True
    elif mutation == "output":
        expected.steps["first"].output = {"value": float("nan")}
    elif mutation == "completed":
        expected.completed_at = datetime.now(UTC)
    elif mutation == "data":
        expected.data = {"private": object()}
    elif mutation == "status":
        expected.status = "running"
    store = InMemorySagaStore()
    store.mark_interrupted_failed = AsyncMock()
    with pytest.raises(EventStoreError, match="Invalid interrupted"):
        await abandon_interrupted(store, expected, **flags())
    store.mark_interrupted_failed.assert_not_awaited()


@pytest.mark.parametrize(
    "field", ["data", "step_output", "error", "status", "updated", "steps"]
)
async def test_stale_snapshot_does_not_change_record(field):
    store = InMemorySagaStore()
    await store.create(record())
    expected = await store.load("id")
    newer = await store.load("id")
    if field == "data":
        newer.data["number"] = True  # bool equals 1 under ordinary Python equality
    elif field == "step_output":
        newer.steps["first"].output["x"] = True
    elif field == "error":
        newer.error = None
    elif field == "status":
        newer.status = SagaStatus.COMPENSATING
    elif field == "updated":
        newer.updated_at = datetime(2000, 1, 1, tzinfo=UTC)
        store._records["id"] = deepcopy(newer)
    elif field == "steps":
        newer.steps.clear()
    if field != "updated":
        # Keep the timestamp identical to exercise comparisons independently.
        store._records["id"] = deepcopy(newer)
    assert await abandon_interrupted(store, expected, **flags()) is False
    assert (await store.load("id")).status is newer.status


@pytest.mark.parametrize("ack", [None, 1, "yes"])
async def test_invalid_ack_is_unknown(ack):
    store = InMemorySagaStore()
    store.mark_interrupted_failed = AsyncMock(return_value=ack)
    with pytest.raises(EventStoreError, match="acknowledgement; outcome unknown"):
        await abandon_interrupted(store, record(), **flags())


async def test_lost_reply_and_adapter_mutation_do_not_change_caller_snapshot():
    store = InMemorySagaStore()
    await store.create(record())
    expected = await store.load("id")
    original = store.mark_interrupted_failed

    async def lost(snapshot):
        assert await original(snapshot)
        snapshot.data["number"] = "mutated"
        raise RuntimeError("private secret")

    store.mark_interrupted_failed = lost
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await abandon_interrupted(store, expected, **flags())
    assert "private" not in str(exc.value)
    assert expected.data == {"number": 1}
    assert (await store.load("id")).status is SagaStatus.FAILED


async def test_old_store_fails_closed():
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await abandon_interrupted(SagaStore(), record(), **flags())


@pytest.mark.parametrize("state", [None, True, "false"])
async def test_sql_abandon_requires_known_idle_transaction(state):
    db = MagicMock()
    db.transaction_manager.in_transaction = state
    db.execute = AsyncMock()
    with pytest.raises(EventStoreError, match="idle transaction"):
        await SqlSagaStore(db).mark_interrupted_failed(record())
    db.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "ack",
    [
        None,
        QueryResult(rows=[], row_count=2, execution_time=0, success=True),
        QueryResult(rows=[], row_count=True, execution_time=0, success=True),
    ],
)
async def test_sql_bad_ack_is_error(ack):
    db = MagicMock()
    db.database_type = "sqlite"
    db.transaction_manager.in_transaction = False
    db.execute = AsyncMock(return_value=ack)
    with pytest.raises(EventStoreError):
        await SqlSagaStore(db).mark_interrupted_failed(record())


@pytest.mark.parametrize(("value", "changed"), [(1, True), (1, 1.0), (0, False)])
async def test_memory_claim_distinguishes_json_types(value, changed):
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", data={"nested": [value]}))
    stale = await store.load("id")
    store._records["id"].data["nested"][0] = changed
    assert await store.claim_pending(stale) is False
    assert (await store.load("id")).status is SagaStatus.PENDING


async def test_memory_claim_refuses_non_json_data():
    store = InMemorySagaStore()
    await store.create(SagaRecord("id", "s", data={"private": object()}))
    with pytest.raises(EventStoreError, match="claim pending"):
        await store.claim_pending(await store.load("id"))
