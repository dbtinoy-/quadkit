"""SQL saga payloads must not be silently coerced or misread."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from quadkit.contracts.data import QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStepRecord


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", [uuid4(), (1, 2), object(), b"secret", float("nan"), {1: "secret"}]
)
@pytest.mark.parametrize("location", ["data", "output"])
async def test_non_json_values_fail_before_store_write(value, location):
    db = MagicMock()
    db.execute = AsyncMock()
    record = SagaRecord("id", "name")
    if location == "data":
        record.data["payload"] = value
    else:
        record.steps["step"] = SagaStepRecord("step", output={"payload": value})
    old = record.updated_at
    with pytest.raises(EventStoreError, match="Could not encode saga record") as exc:
        await SqlSagaStore(db).save(record)
    assert "secret" not in str(exc.value)
    assert record.updated_at == old
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", ['{"a":1,"a":2}', '{"a":NaN}', '{"a":1e999}', '{"a":"\\ud800"}']
)
async def test_corrupt_saga_json_fails_closed(raw):
    db = MagicMock()
    row = {
        "saga_id": "id",
        "saga_name": "name",
        "status": "pending",
        "data": raw,
        "steps": "{}",
        "created_at": "2025-01-01T00:00:00",
        "updated_at": "2025-01-01T00:00:00",
        "completed_at": None,
        "error": None,
    }
    db.execute_query = AsyncMock(return_value=QueryResult([row], 1, 0, True))
    with pytest.raises(EventStoreError, match="Invalid saga database record") as exc:
        await SqlSagaStore(db).load("id")
    assert raw not in str(exc.value)
    assert exc.value.__suppress_context__
