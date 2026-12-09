"""Safe table identifiers and lock provider acknowledgement boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.sql.stores.locks import DatabaseLockStore
from quadkit.sql.stores.secrets import DatabaseSecretStore
from quadkit.sql.stores.state import DatabaseStateStore


@pytest.mark.parametrize(
    "store", [DatabaseLockStore, DatabaseSecretStore, DatabaseStateStore]
)
@pytest.mark.parametrize(
    "name", ["", "a.b", "x; DROP TABLE x", 'x"', "x\n", "x--", "1x", "x" * 64, None]
)
def test_store_rejects_unsafe_table_identifiers_before_io(store, name):
    db = type("DB", (), {})()
    db.execute = AsyncMock()
    with pytest.raises(ValueError, match="Invalid SQL store table name"):
        store(db, table_name=name)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        SimpleNamespace(success=False, row_count=1),
        SimpleNamespace(success=True, row_count=True),
        SimpleNamespace(success=True, row_count=2),
        SimpleNamespace(success=True, row_count=None),
    ],
)
@pytest.mark.parametrize("operation", ["acquire", "release", "extend"])
async def test_lock_write_rejects_invalid_provider_response(result, operation):
    db = type("DB", (), {})()
    db.execute_query = AsyncMock(return_value=result)
    store = DatabaseLockStore(db, auto_create_tables=False)
    args = ("lock", "owner") if operation == "release" else ("lock", "owner", 10)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await getattr(store, operation)(*args)


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, 2**31])
async def test_invalid_ttl_does_not_touch_database(ttl):
    db = type("DB", (), {})()
    db.execute_query = AsyncMock()
    store = DatabaseLockStore(db)
    with pytest.raises(ValueError, match="ttl must"):
        await store.acquire("lock", "owner", ttl)
    with pytest.raises(ValueError, match="ttl must"):
        await store.extend("lock", "owner", ttl)
    db.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_schema_ack_does_not_mark_schema_ready():
    db = type("DB", (), {})()
    db.execute_query = AsyncMock(return_value=None)
    store = DatabaseLockStore(db)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="initialization failed"):
            await store.acquire("lock", "owner", 1)
    assert db.execute_query.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows", [[], [{"lease_live": False}], [{"lease_live": 1}], [{}], None]
)
async def test_acquire_requires_a_live_returned_lease(rows):
    db = type("DB", (), {})()
    db.execute_query = AsyncMock(
        return_value=SimpleNamespace(success=True, row_count=1, rows=rows)
    )
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await DatabaseLockStore(db, auto_create_tables=False).acquire("x", "owner", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["release", "extend"])
@pytest.mark.parametrize("rows", [[{}], [{"lock_name": "other"}], [None], []])
async def test_owned_mutation_requires_matching_returned_row(operation, rows):
    db = type("DB", (), {})()
    db.execute_query = AsyncMock(
        return_value=SimpleNamespace(success=True, row_count=1, rows=rows)
    )
    args = ("lock", "owner") if operation == "release" else ("lock", "owner", 1)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await getattr(DatabaseLockStore(db, auto_create_tables=False), operation)(*args)
