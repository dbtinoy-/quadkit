"""Strict mapping keeps supported first attempts and durable replay aligned."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.mailer import EmailMessage
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.mailer_channel import MailerDeliveryChannel
from quadkit.notification.delivery.retry import DeferredRetryMailer
from quadkit.notification.delivery.stores import MemoryDeliveryStore, SqlDeliveryStore
from quadkit.notification.delivery.worker import flush_retries
from quadkit.notification.mailer.retrying_mailer import RetryingMailer
from quadkit.result import Ok


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"unknown": "ignored previously"},
        {"html_body": 7},
        {"reply_to": []},
        {"headers": {"X-Flag": 1}},
        {"headers": {"Bad:Name": "x"}},
        {"headers": {"X-Flag": "ok\nBcc: victim@example.test"}},
        {"from_name": "bad\rvalue"},
        {"attachments": []},
    ],
)
@pytest.mark.parametrize("with_checker", [False, True])
async def test_invalid_options_denied_before_consent_and_transport(
    options, with_checker
):
    backend = Mock(send=AsyncMock())
    checker = Mock(has_consent=AsyncMock(return_value=True))
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker if with_checker else None
    )
    msg = DeliveryMessage("email", "a@example.test", "s", "b", {"email": options})
    assert (await dispatcher.send(msg)).is_err()
    checker.has_consent.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["inline", "deferred", "store"])
@pytest.mark.parametrize("field", ["bad_address", "routing_header", "missing_subject"])
async def test_unreplayable_initial_mail_rejected_before_side_effects(which, field):
    message = EmailMessage(
        to=["bad" if field == "bad_address" else "a@example.test"],
        subject="" if field == "missing_subject" else "s",
        headers={"Bcc": "other@example.test"} if field == "routing_header" else {},
    )
    backend = Mock(send=AsyncMock())
    store = MemoryDeliveryStore()
    if which == "inline":
        operation = RetryingMailer(backend, store).send(message)
    elif which == "deferred":
        operation = DeferredRetryMailer(backend, store).send(message)
    else:
        operation = store.create_pending(message)
    with pytest.raises(ValueError, match=r"invalid email|email requires"):
        await operation
    assert await store.due_deliveries() == []
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_sql_restart_replays_same_canonical_message_with_empty_options(
    tmp_path, monkeypatch
):
    from quadkit.primitives import clock
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(clock, "now", lambda: now)
    path = str(tmp_path / "replay.sqlite")
    db = SQLiteProvider(path)
    await db.connect()
    captured = []

    async def failing_backend(message):
        captured.append(message)
        raise OSError("private")

    original = EmailMessage(
        to=[" a@example.test, b@example.test "],
        subject="s",
        body="b",
        html_body="",
        from_email="",
        from_name="",
        reply_to="",
        cc=[" c@example.test "],
        bcc=[" d@example.test "],
        headers={"X-Trace": "value"},
    )
    result = await DeferredRetryMailer(
        Mock(send=failing_backend), SqlDeliveryStore(db), base_delay=1
    ).send(original)
    assert result.is_ok()
    await db.disconnect()
    monkeypatch.setattr(clock, "now", lambda: now + timedelta(seconds=2))
    db = SQLiteProvider(path)
    await db.connect()
    try:
        replay = Mock(send=AsyncMock(return_value=Ok("accepted")))
        checker = Mock(has_consent=AsyncMock(return_value=True))
        dispatcher = NotificationDeliveryDispatcher(
            [MailerDeliveryChannel(replay)], checker
        )
        assert (
            await flush_retries(
                SqlDeliveryStore(db), dispatcher, base_delay=1, max_delay=1
            )
            == 1
        )
        assert replay.send.await_args.args[0] == captured[0]
        assert captured[0].to == ["a@example.test", "b@example.test"]
        assert captured[0].cc == ["c@example.test"]
        assert captured[0].html_body == captured[0].reply_to == ""
        assert [
            call.kwargs["recipient"] for call in checker.has_consent.await_args_list
        ] == ["a@example.test", "b@example.test", "c@example.test", "d@example.test"]
    finally:
        await db.disconnect()
