"""Consent and delivery diagnostics do not trust opaque provider values."""

from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.mailer import EmailMessage
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.mailer_channel import MailerDeliveryChannel
from quadkit.notification.delivery.retry import DeferredRetryMailer
from quadkit.notification.delivery.stores import MemoryDeliveryStore
from quadkit.notification.delivery.worker import flush_retries
from quadkit.result import Err, Ok


class Channel:
    channel = "email"

    def __init__(self):
        self.send = AsyncMock(return_value=Ok("receipt"))


def message():
    return DeliveryMessage("email", "user@example.test", "subject", "body")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision", [False, None, 1, "yes", Ok(True), Err(ValueError("secret"))]
)
async def test_only_actual_true_grants_consent(decision):
    channel = Channel()
    checker = Mock(has_consent=AsyncMock(return_value=decision))
    result = await NotificationDeliveryDispatcher([channel], checker).send(message())
    assert result.is_err()
    channel.send.assert_not_awaited()
    assert "secret" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_consent_failure_is_redacted_and_never_dispatches():
    channel = Channel()
    checker = Mock(has_consent=AsyncMock(side_effect=RuntimeError("secret")))
    result = await NotificationDeliveryDispatcher([channel], checker).send(message())
    assert result.is_err()
    assert "secret" not in repr(result.unwrap_err())
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_true_dispatches_once():
    channel = Channel()
    checker = Mock(has_consent=AsyncMock(return_value=True))
    result = await NotificationDeliveryDispatcher([channel], checker).send(message())
    assert result.is_ok()
    channel.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("throws", [False, True])
async def test_deferred_mailer_redacts_backend_errors_in_state(throws):
    store = MemoryDeliveryStore()
    backend = Mock()
    backend.send = AsyncMock(
        side_effect=RuntimeError("private password") if throws else None,
        return_value=Err(RuntimeError("private password")),
    )
    outcome = await DeferredRetryMailer(backend, store, max_retries=1).send(
        EmailMessage(to=["user@example.test"], subject="subject", body="body")
    )
    assert outcome.is_err()
    delivery_id = outcome.unwrap_err().delivery_id
    record = await store.get_delivery(delivery_id)
    assert record.last_error == "RuntimeError"
    assert store._attempts[delivery_id][0]["error"] == "RuntimeError"


@pytest.mark.asyncio
@pytest.mark.parametrize("throws", [False, True])
async def test_worker_redacts_provider_errors_in_history_and_logs(throws, monkeypatch):
    from quadkit.notification.delivery import worker

    log = Mock()
    monkeypatch.setattr(worker, "logger", log)
    store = MemoryDeliveryStore()
    delivery_id = await store.create_pending(message())
    dispatcher = Mock()
    dispatcher.send = AsyncMock(
        side_effect=RuntimeError("private password") if throws else None,
        return_value=Err(RuntimeError("private password")),
    )
    assert await flush_retries(store, dispatcher, max_attempts=1) == 0
    record = await store.get_delivery(delivery_id)
    assert record.last_error == "RuntimeError"
    assert store._attempts[delivery_id][0]["error"] == "RuntimeError"
    assert "private password" not in repr(log.mock_calls)


@pytest.mark.asyncio
async def test_mailer_adapter_does_not_return_backend_error_text():
    backend = Mock(send=AsyncMock(return_value=Err(RuntimeError("private password"))))
    result = await MailerDeliveryChannel(backend).send(message())
    assert result.is_err()
    assert "private password" not in repr(result.unwrap_err())
    assert result.unwrap_err().details["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_legacy_last_error_not_logged_during_exhaustion(monkeypatch):
    from quadkit.notification.delivery import worker

    log = Mock()
    monkeypatch.setattr(worker, "logger", log)
    store = MemoryDeliveryStore()
    delivery_id = await store.create_pending(message())
    store._state[delivery_id]["attempts"] = 1
    store._state[delivery_id]["last_error"] = "old private password"
    dispatcher = Mock(send=AsyncMock())
    assert await flush_retries(store, dispatcher, max_attempts=1) == 0
    assert "private password" not in repr(log.mock_calls)
    assert (
        await store.get_delivery(delivery_id)
    ).last_error == "maximum delivery attempts exhausted"
    dispatcher.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_sqlite_worker_persists_redacted_error(tmp_path):
    from quadkit.notification.delivery.stores import SqlDeliveryStore
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "delivery.sqlite"))
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        delivery_id = await store.create_pending(message())
        dispatcher = Mock(send=AsyncMock(side_effect=RuntimeError("private token")))
        assert await flush_retries(store, dispatcher, max_attempts=1) == 0
        record = await store.get_delivery(delivery_id)
        assert record.last_error == "RuntimeError"
        attempts = await db.execute_query(
            "SELECT error FROM notification_delivery_state_attempts WHERE delivery_id = ?",
            [delivery_id],
        )
        assert attempts.rows[0]["error"] == "RuntimeError"
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_consent_cancellation_propagates_without_sending():
    import asyncio

    channel = Channel()
    checker = Mock(has_consent=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await NotificationDeliveryDispatcher([channel], checker).send(message())
    channel.send.assert_not_awaited()
