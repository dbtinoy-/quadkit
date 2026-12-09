"""Provider and acknowledgement failures for state and secret stores."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.sql.stores.secrets import DatabaseSecretStore
from quadkit.sql.stores.state import DatabaseStateStore


@pytest.fixture
def db():
    provider = type("DB", (), {})()
    provider.execute_query = AsyncMock()
    return provider


def response(rows, *, count=None, success=True):
    return SimpleNamespace(
        success=success, rows=rows, row_count=len(rows) if count is None else count
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("store_cls", "operation", "args"),
    [
        (DatabaseStateStore, "get", ("key",)),
        (DatabaseStateStore, "set", ("key", 1)),
        (DatabaseStateStore, "delete", ("key",)),
        (DatabaseStateStore, "exists", ("key",)),
        (DatabaseStateStore, "expire", ("key", 1)),
        (DatabaseStateStore, "ttl", ("key",)),
        (DatabaseSecretStore, "get", ("name",)),
        (DatabaseSecretStore, "set", ("name", "secret")),
        (DatabaseSecretStore, "delete", ("name",)),
    ],
)
@pytest.mark.parametrize(
    "bad",
    [
        None,
        response([], success=False),
        response([], count=True),
        response([], count=1),
        response([None]),
    ],
)
async def test_bad_provider_response_is_not_success(
    db, store_cls, operation, args, bad
):
    db.execute_query.return_value = bad
    with pytest.raises(RuntimeError, match="Invalid SQL store response"):
        await getattr(store_cls(db, auto_create_tables=False), operation)(*args)


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.1, "1", 2**31])
async def test_state_invalid_ttl_rejected_before_io(db, ttl):
    store = DatabaseStateStore(db)
    for method, args in [
        (store.set, ("k", 1, ttl)),
        (store.set_many, ({}, ttl)),
        (store.expire, ("k", ttl)),
    ]:
        with pytest.raises(ValueError, match="ttl"):
            await method(*args)
    db.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_serialization_failure_before_any_state_write(db):
    store = DatabaseStateStore(db)
    recursive = []
    recursive.append(recursive)
    with pytest.raises((TypeError, ValueError)):
        await store.set_many({"first": "ok", "bad": recursive})
    db.execute_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows", [[], [{"key": "other"}], [{"key": "a"}, {"key": "a"}], [{"key": "a"}]]
)
async def test_state_bulk_requires_every_returned_key(db, rows):
    db.execute_query.return_value = response(rows)
    with pytest.raises(RuntimeError, match="SQL"):
        await DatabaseStateStore(db, auto_create_tables=False).set_many(
            {"a": 1, "b": 2}
        )


@pytest.mark.asyncio
async def test_secret_set_requires_exact_returned_name(db):
    db.execute_query.return_value = response([])
    with pytest.raises(RuntimeError, match="not acknowledged"):
        await DatabaseSecretStore(db, auto_create_tables=False).set(
            "sensitive-name", "sensitive-value"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [DatabaseStateStore, DatabaseSecretStore])
async def test_failed_schema_response_is_retried(db, cls):
    db.execute_query.return_value = response([], success=False)
    store = cls(db)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="Invalid SQL store response"):
            await store.get("key")
    assert db.execute_query.await_count == 2


@pytest.mark.asyncio
async def test_corrupt_state_is_not_treated_as_missing(db):
    db.execute_query.return_value = response([{"key": "k", "value": "broken json"}])
    with pytest.raises(RuntimeError, match="Invalid SQL state value"):
        await DatabaseStateStore(db, auto_create_tables=False).get("k")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        {"key": "a", "value": "wrong", "expiry_valid": True},
        {"key": "a", "value": "1", "expiry_valid": False},
        {"key": "a", "value": "1", "expiry_valid": 1},
    ],
)
async def test_state_set_requires_matching_value_and_valid_expiry(db, row):
    db.execute_query.return_value = response([row])
    with pytest.raises(RuntimeError, match="not fully acknowledged"):
        await DatabaseStateStore(db, auto_create_tables=False).set("a", 1, 30)


@pytest.mark.asyncio
async def test_expire_requires_valid_returned_deadline(db):
    db.execute_query.return_value = response([{"key": "a", "expiry_valid": False}])
    with pytest.raises(RuntimeError, match="expiry not acknowledged"):
        await DatabaseStateStore(db, auto_create_tables=False).expire("a", 10)


@pytest.mark.asyncio
async def test_secret_set_requires_value_match_without_echoing_secret(db):
    db.execute_query.return_value = response([{"name": "name", "value_matches": False}])
    with pytest.raises(RuntimeError, match="not acknowledged") as error:
        await DatabaseSecretStore(db, auto_create_tables=False).set(
            "name", "sensitive-value"
        )
    assert "sensitive-value" not in str(error.value)
