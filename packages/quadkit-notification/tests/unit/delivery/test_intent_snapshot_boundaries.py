"""Snapshot queued intent and bind consent to the actual dispatched message."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.stores import MemoryDeliveryStore, SqlDeliveryStore
from quadkit.result import Ok


@pytest.mark.asyncio
async def test_dispatch_snapshots_complete_message_before_awaiting_consent():
    entered, proceed = asyncio.Event(), asyncio.Event()
    seen = []

    async def consent(**kwargs):
        seen.append(kwargs)
        entered.set()
        await proceed.wait()
        return True

    checker = Mock(has_consent=AsyncMock(side_effect=consent))
    channel = Mock(channel="email", send=AsyncMock(return_value=Ok("sent")))
    original = DeliveryMessage(
        "email",
        "a",
        "subject",
        "body",
        {"topic": "news", "email": {"cc": ["original"]}},
    )
    task = asyncio.create_task(
        NotificationDeliveryDispatcher([channel], checker).send(original)
    )
    await asyncio.wait_for(entered.wait(), 2)
    original.metadata["topic"] = "other"
    original.metadata["email"]["cc"].append("injected")
    object.__setattr__(original, "recipient", "other")
    object.__setattr__(original, "body", "changed")
    proceed.set()
    assert (await task).is_ok()
    actual = channel.send.await_args.args[0]
    assert seen == [{"channel": "email", "recipient": "a", "topic": "news"}]
    assert actual.recipient == "a"
    assert actual.body == "body"
    assert actual.metadata == {"topic": "news", "email": {"cc": ["original"]}}


@pytest.mark.asyncio
async def test_memory_store_isolates_nested_inputs_and_all_reads():
    store = MemoryDeliveryStore()
    metadata = {"nested": [{"x": [1]}]}
    message = DeliveryMessage("email", "a", metadata=metadata)
    key = await store.create_pending(message)
    metadata["nested"][0]["x"].append(2)
    message.metadata["nested"][0]["x"].append(3)
    first = await store.get_delivery(key)
    first.message.metadata["nested"][0]["x"].append(4)
    due = await store.due_deliveries()
    assert due[0].message.metadata == {"nested": [{"x": [1]}]}
    due[0].message.metadata["nested"][0]["x"].append(5)
    assert (await store.get_delivery(key)).message.metadata == {"nested": [{"x": [1]}]}


@pytest.mark.asyncio
async def test_sql_snapshots_before_initialization_await():
    store = SqlDeliveryStore(Mock(name="db"))
    entered, proceed = asyncio.Event(), asyncio.Event()
    saved = []

    async def ensure():
        entered.set()
        await proceed.wait()

    async def insert(table, row):
        saved.append(row)
        return Mock(success=True, affected_rows=1)

    store._ensure_table = ensure
    store._db.execute_insert = AsyncMock(side_effect=insert)
    message = DeliveryMessage("email", "a", metadata={"x": [1]})
    task = asyncio.create_task(store.create_pending(message))
    await asyncio.wait_for(entered.wait(), 2)
    message.metadata["x"].append(2)
    proceed.set()
    await task
    assert saved[0]["message"]["metadata"] == {"x": [1]}


def cyclic():
    obj = []
    obj.append(obj)
    return obj


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        float("nan"),
        float("inf"),
        object(),
        (1, 2),
        {1: "value"},
        cyclic(),
        "\ud800",
        {"x": "\ud800"},
    ],
)
async def test_invalid_metadata_rejected_before_store_or_dispatch(bad):
    message = DeliveryMessage("email", "a", metadata={"private": bad})
    store = MemoryDeliveryStore()
    with pytest.raises((ValueError, TypeError, UnicodeError)):
        await store.create_pending(message)
    assert not store._state
    checker = Mock(has_consent=AsyncMock(return_value=True))
    channel = Mock(channel="email", send=AsyncMock())
    result = await NotificationDeliveryDispatcher([channel], checker).send(message)
    assert result.is_err()
    assert "private" not in str(result.unwrap_err())
    checker.has_consent.assert_not_awaited()
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", [False, 1, ["news"], {"x": "news"}])
async def test_invalid_topic_cannot_reach_consent_checker(topic):
    checker = Mock(has_consent=AsyncMock(return_value=True))
    channel = Mock(channel="email", send=AsyncMock())
    result = await NotificationDeliveryDispatcher([channel], checker).send(
        DeliveryMessage("email", "a", metadata={"topic": topic})
    )
    assert result.is_err()
    checker.has_consent.assert_not_awaited()
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_sql_snapshot_survives_restart_and_isolates_reads(tmp_path):
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    path = str(tmp_path / "intent.sqlite")
    db = SQLiteProvider(path)
    await db.connect()
    message = DeliveryMessage(
        "email", "a", metadata={"topic": "news", "headers": {"x": [1]}}
    )
    try:
        key = await SqlDeliveryStore(db).create_pending(message)
        message.metadata["headers"]["x"].append(2)
    finally:
        await db.disconnect()
    db = SQLiteProvider(path)
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        first = await store.get_delivery(key)
        assert first.message.metadata == {"topic": "news", "headers": {"x": [1]}}
        first.message.metadata["headers"]["x"].append(3)
        assert (await store.get_delivery(key)).message.metadata == {
            "topic": "news",
            "headers": {"x": [1]},
        }
    finally:
        await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", ['{"metadata":', "[]", '{"metadata": 5}', '{"metadata": {"x": NaN}}']
)
async def test_sql_corrupt_payload_aborts_worker_before_claim_or_consent(
    payload, tmp_path
):
    from quadkit.notification.delivery.worker import flush_retries
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "invalid.sqlite"))
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        key = await store.create_pending(
            DeliveryMessage("email", "a", metadata={"topic": "news"})
        )
        await db.execute_query(
            "UPDATE notification_delivery_state SET message = ? WHERE delivery_id = ?",
            [payload, key],
        )
        checker = Mock(has_consent=AsyncMock(return_value=True))
        channel = Mock(channel="email", send=AsyncMock())
        with pytest.raises(RuntimeError, match="invalid payload"):
            await flush_retries(
                store, NotificationDeliveryDispatcher([channel], checker)
            )
        checker.has_consent.assert_not_awaited()
        channel.send.assert_not_awaited()
        row = await db.execute_query(
            "SELECT status FROM notification_delivery_state WHERE delivery_id = ?",
            [key],
        )
        assert row.rows[0]["status"] == "pending"
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_real_mail_channel_uses_metadata_captured_before_consent():
    from quadkit.notification.delivery.mailer_channel import MailerDeliveryChannel

    entered, proceed = asyncio.Event(), asyncio.Event()

    async def consent(**kwargs):
        entered.set()
        await proceed.wait()
        return kwargs["topic"] == "news"

    backend = Mock(send=AsyncMock(return_value=Ok("receipt")))
    checker = Mock(has_consent=AsyncMock(side_effect=consent))
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    )
    message = DeliveryMessage(
        "email",
        "primary@example.test",
        "s",
        "b",
        {"topic": "news", "email": {"bcc": ["allowed@example.test"]}},
    )
    task = asyncio.create_task(dispatcher.send(message))
    await asyncio.wait_for(entered.wait(), 2)
    message.metadata["email"]["bcc"].append("injected@example.test")
    message.metadata["topic"] = "different"
    proceed.set()
    assert (await task).is_ok()
    sent = backend.send.await_args.args[0]
    assert sent.bcc == ["allowed@example.test"]
    assert checker.has_consent.await_args.kwargs["topic"] == "news"


@pytest.mark.asyncio
async def test_sql_invalid_metadata_fails_before_schema_or_write():
    db = Mock()
    store = SqlDeliveryStore(db)
    store._ensure_table = AsyncMock()
    with pytest.raises(TypeError, match="JSON"):
        await store.create_pending(
            DeliveryMessage("email", "a", metadata={"bad": object()})
        )
    store._ensure_table.assert_not_awaited()


@pytest.mark.asyncio
async def test_deep_metadata_is_rejected_without_dispatch():
    metadata = {}
    cursor = metadata
    for _ in range(102):
        child = {}
        cursor["nested"] = child
        cursor = child
    message = DeliveryMessage("email", "a", metadata=metadata)
    channel = Mock(channel="email", send=AsyncMock())
    result = await NotificationDeliveryDispatcher([channel]).send(message)
    assert result.is_err()
    channel.send.assert_not_awaited()
