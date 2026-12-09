"""Full-snapshot conditional checkpoints are not a durable execution lease."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
    abandon_interrupted,
)
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.store import InMemorySagaStore, SagaStore

pytestmark = pytest.mark.asyncio


def active(status=SagaStatus.RUNNING):
    return SagaRecord(
        "id",
        "order",
        status=status,
        data={"x": 1},
        runner_kind="sequential",
        definition_version="v1",
        error="original",
        steps={
            "step": SagaStepRecord(
                "step", status=SagaStepStatus.COMPLETED, output={"x": 1}
            )
        },
    )


def next_record(prior, status=None):
    result = deepcopy(prior)
    result.status = status or prior.status
    result.updated_at = prior.updated_at + timedelta(microseconds=1)
    return result


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (SagaStatus.RUNNING, SagaStatus.RUNNING),
        (SagaStatus.RUNNING, SagaStatus.COMPENSATING),
        (SagaStatus.RUNNING, SagaStatus.COMPLETED),
        (SagaStatus.RUNNING, SagaStatus.FAILED),
        (SagaStatus.COMPENSATING, SagaStatus.COMPENSATING),
        (SagaStatus.COMPENSATING, SagaStatus.COMPENSATED),
        (SagaStatus.COMPENSATING, SagaStatus.FAILED),
    ],
)
async def test_valid_transitions_compare_full_state_and_preserve_input(source, target):
    store = InMemorySagaStore()
    await store.create(active(source))
    expected = await store.load("id")
    following = next_record(expected, target)
    following.data["x"] = 3
    if target in (SagaStatus.COMPLETED, SagaStatus.COMPENSATED, SagaStatus.FAILED):
        following.completed_at = datetime.now(UTC)
    first, second = await asyncio.gather(
        store.save_checkpoint(expected, following),
        store.save_checkpoint(expected, following),
    )
    assert (first, second).count(True) == 1
    assert (first, second).count(False) == 1
    assert await store.load("id") == following
    assert expected.data == {"x": 1}
    following.data["x"] = 99
    assert (await store.load("id")).data == {"x": 3}


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (SagaStatus.RUNNING, SagaStatus.PENDING),
        (SagaStatus.RUNNING, SagaStatus.COMPENSATED),
        (SagaStatus.COMPENSATING, SagaStatus.RUNNING),
        (SagaStatus.COMPENSATING, SagaStatus.COMPLETED),
        (SagaStatus.FAILED, SagaStatus.RUNNING),
    ],
)
async def test_illegal_transitions_never_write(source, target):
    store = InMemorySagaStore()
    await store.create(active(source))
    prior = await store.load("id")
    with pytest.raises(EventStoreError):
        await store.save_checkpoint(prior, next_record(prior, target))
    assert await store.load("id") == prior


@pytest.mark.parametrize(
    "field",
    [
        "saga_id",
        "saga_name",
        "created_at",
        "runner_kind",
        "definition_version",
        "updated_at",
        "bad_data",
        "bad_step",
        "active_completed",
    ],
)
async def test_invalid_successor_never_writes(field):
    store = InMemorySagaStore()
    await store.create(active())
    prior = await store.load("id")
    following = next_record(prior)
    if field == "saga_id":
        following.saga_id = "other"
    elif field == "saga_name":
        following.saga_name = "other"
    elif field == "created_at":
        following.created_at += timedelta(seconds=1)
    elif field == "runner_kind":
        following.runner_kind = "graph"
    elif field == "definition_version":
        following.definition_version = "v2"
    elif field == "updated_at":
        following.updated_at = prior.updated_at
    elif field == "bad_data":
        following.data["x"] = float("nan")
    elif field == "bad_step":
        following.steps["step"].attempts = True
    else:
        following.completed_at = datetime.now(UTC)
    with pytest.raises(EventStoreError):
        await store.save_checkpoint(prior, following)
    assert await store.load("id") == prior


@pytest.mark.parametrize(
    "field", ["status", "data", "output", "error", "version", "updated", "completed"]
)
async def test_stale_expected_cannot_overwrite(field):
    store = InMemorySagaStore()
    await store.create(active())
    prior = await store.load("id")
    following = next_record(prior)
    current = store._records["id"]
    if field == "status":
        current.status = SagaStatus.COMPENSATING
    elif field == "data":
        current.data["x"] = True
    elif field == "output":
        current.steps["step"].output["x"] = True
    elif field == "error":
        current.error = None
    elif field == "version":
        current.definition_version = "v2"
    elif field == "updated":
        current.updated_at += timedelta(microseconds=1)
    else:
        current.completed_at = datetime.now(UTC)
    before = deepcopy(current)
    assert not await store.save_checkpoint(prior, following)
    assert await store.load("id") == before


async def test_abandonment_invalidates_stale_checkpoint_but_not_already_applied_effects():
    store = InMemorySagaStore()
    await store.create(active())
    prior = await store.load("id")
    effects = ["already-applied"]
    assert await abandon_interrupted(
        store, prior, confirm_fenced=True, confirm_reconciled=True
    )
    assert not await store.save_checkpoint(
        prior, next_record(prior, SagaStatus.COMPLETED)
    )
    assert (await store.load("id")).status is SagaStatus.FAILED
    assert effects == ["already-applied"]


async def test_missing_record_does_not_upsert():
    store = InMemorySagaStore()
    prior = active()
    assert not await store.save_checkpoint(prior, next_record(prior))
    assert await store.load("id") is None


async def test_legacy_store_fails_closed():
    prior = active()
    with pytest.raises(NotImplementedError):
        await SagaStore().save_checkpoint(prior, next_record(prior))


@pytest.mark.parametrize("state", [None, True, "false"])
async def test_sql_requires_known_idle_transaction(state):
    db = MagicMock()
    db.transaction_manager.in_transaction = state
    db.execute = AsyncMock()
    prior = active()
    with pytest.raises(EventStoreError, match="idle transaction"):
        await SqlSagaStore(db).save_checkpoint(prior, next_record(prior))
    db.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "ack",
    [
        None,
        QueryResult(rows=[], row_count=2, execution_time=0, success=True),
        QueryResult(rows=[], row_count=True, execution_time=0, success=True),
        QueryResult(rows=[], row_count=1, execution_time=0, success=False),
    ],
)
async def test_sql_invalid_acknowledgement_is_error(ack):
    db = MagicMock()
    db.database_type = "sqlite"
    db.transaction_manager.in_transaction = False
    db.execute = AsyncMock(return_value=ack)
    prior = active()
    with pytest.raises(EventStoreError):
        await SqlSagaStore(db).save_checkpoint(prior, next_record(prior))
