"""Delivery SQL acknowledgements must distinguish absence from unknown outcomes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.stores import SqlDeliveryStore
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


def store_with_mock():
    db = MagicMock(name="db")
    db.name = "sqlite"
    db.execute_query = AsyncMock()
    db.execute_insert = AsyncMock()
    db.execute_update = AsyncMock()
    store = SqlDeliveryStore(db)
    store._initialized = True
    return store, db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [None, False, object(), SimpleNamespace(success=False, error_message="secret")],
)
async def test_bad_query_status_never_masquerades_as_empty(bad):
    store, db = store_with_mock()
    db.execute_query.return_value = bad
    for operation in [lambda: store.get_delivery("id"), store.due_deliveries]:
        with pytest.raises(RuntimeError) as exc:
            await operation()
        assert "secret" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [None, (), "bad", [object()], [{"id": 1}, {"id": 2}]])
async def test_bad_get_rows_never_become_absent(rows):
    store, db = store_with_mock()
    db.execute_query.return_value = SimpleNamespace(success=True, rows=rows)
    with pytest.raises(RuntimeError, match="invalid rows"):
        await store.get_delivery("id")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, False, True, -1, 2, "1"])
async def test_claim_rejects_malformed_counts(count):
    store, db = store_with_mock()
    db.execute_update.return_value = SimpleNamespace(success=True, affected_rows=count)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await store.claim_delivery("id")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, False, True, -1, 0, 2, "1"])
async def test_insert_and_settlement_require_exactly_one(count):
    store, db = store_with_mock()
    result = SimpleNamespace(success=True, affected_rows=count)
    db.execute_insert.return_value = result
    db.execute_update.return_value = result
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await store.create_pending(DeliveryMessage("email", "a", "subject", "body"))
    for operation in [
        lambda: store.mark_delivered("id"),
        lambda: store.mark_failed("id"),
        lambda: store.schedule_retry("id", 1),
    ]:
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await operation()


@pytest.mark.asyncio
async def test_claim_zero_is_not_found_or_not_due():
    store, db = store_with_mock()
    db.execute_update.return_value = SimpleNamespace(success=True, affected_rows=0)
    assert await store.claim_delivery("id") is False
    db.execute_update.return_value = SimpleNamespace(success=True, affected_rows=1)
    assert await store.claim_delivery("id") is True


@pytest.mark.asyncio
async def test_sqlite_trigger_suppression_fails_instead_of_acknowledging(tmp_path):
    db = SQLiteProvider(str(tmp_path / "acks.sqlite"))
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        await store.initialize()
        await db.execute_query(
            "CREATE TRIGGER suppress_delivery_insert BEFORE INSERT ON notification_delivery_state "
            "BEGIN SELECT RAISE(IGNORE); END"
        )
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await store.create_pending(DeliveryMessage("email", "a", "subject", "body"))
        await db.execute_query("DROP TRIGGER suppress_delivery_insert")
        delivery_id = await store.create_pending(
            DeliveryMessage("email", "a", "subject", "body")
        )
        assert await store.claim_delivery(delivery_id)
        await db.execute_query(
            "CREATE TRIGGER suppress_delivery_update BEFORE UPDATE ON notification_delivery_state "
            "BEGIN SELECT RAISE(IGNORE); END"
        )
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await store.mark_delivered(delivery_id)
        assert (await store.get_delivery(delivery_id)).status == "processing"
    finally:
        await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows",
    [
        None,
        {},
        [{}],
        [{"delivery_id": None}],
        [{"delivery_id": ""}],
        [{"delivery_id": 5}],
        [{"delivery_id": "a"}, {"delivery_id": "b"}],
    ],
)
async def test_malformed_idempotency_lookup_never_creates_or_returns(rows):
    store, db = store_with_mock()
    db.execute_query.return_value = SimpleNamespace(success=True, rows=rows)
    with pytest.raises(RuntimeError, match="invalid rows"):
        await store.create_pending(
            DeliveryMessage("email", "a", "s", "b", idempotency_key="key")
        )
    db.execute_insert.assert_not_awaited()


@pytest.mark.asyncio
async def test_sqlite_bad_ack_propagates_and_rolls_back_caller_transaction(tmp_path):
    db = SQLiteProvider(str(tmp_path / "transaction.sqlite"))
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        await store.initialize()
        delivery_ids = []

        async def transaction():
            async with db.transaction():
                delivery_ids.append(
                    await store.create_pending(DeliveryMessage("email", "a", "s", "b"))
                )
                await store.mark_delivered("missing")

        with pytest.raises(RuntimeError, match="outcome unknown"):
            await transaction()
        assert await store.get_delivery(delivery_ids[0]) is None
    finally:
        await db.disconnect()
