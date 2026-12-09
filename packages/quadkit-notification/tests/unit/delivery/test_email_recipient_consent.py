"""Built-in email checks all actual envelope recipients before sending."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.notification.delivery import DeliveryStatus
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.mailer_channel import MailerDeliveryChannel
from quadkit.notification.delivery.stores import SqlDeliveryStore
from quadkit.notification.delivery.worker import flush_retries
from quadkit.primitives import clock
from quadkit.result import Ok
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


def mail(to="a@example.test, b@example.test", cc=None, bcc=None, headers=None):
    return DeliveryMessage(
        "email",
        to,
        "subject",
        "body",
        {
            "topic": "news",
            "email": {"cc": cc or [], "bcc": bcc or [], "headers": headers or {}},
        },
    )


@pytest.mark.asyncio
async def test_consent_and_smtp_envelope_cover_to_cc_bcc():
    from quadkit.notification.mailer.smtp_mailer import SMTPMailer

    smtp = SMTPMailer(use_tls=False)
    smtp._send_sync = Mock()
    checker = Mock(has_consent=AsyncMock(return_value=True))
    dispatcher = NotificationDeliveryDispatcher([MailerDeliveryChannel(smtp)], checker)
    result = await dispatcher.send(
        mail(cc=[" c@example.test "], bcc=["d@example.test"])
    )
    assert result.is_ok()
    expected = ["a@example.test", "b@example.test", "c@example.test", "d@example.test"]
    assert [
        call.kwargs["recipient"] for call in checker.has_consent.await_args_list
    ] == expected
    assert all(
        call.kwargs["topic"] == "news" for call in checker.has_consent.await_args_list
    )
    mime, envelope = smtp._send_sync.call_args.args
    assert envelope == expected
    assert mime.get("Bcc") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denied", ["a@example.test", "b@example.test", "c@example.test", "d@example.test"]
)
async def test_denial_of_any_recipient_prevents_whole_send(denied):
    async def consent(**kwargs):
        return kwargs["recipient"] != denied

    checker = Mock(has_consent=AsyncMock(side_effect=consent))
    backend = Mock(send=AsyncMock(return_value=Ok("sent")))
    result = await NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    ).send(mail(cc=["c@example.test"], bcc=["d@example.test"]))
    assert result.is_err()
    assert denied not in str(result.unwrap_err())
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "victim@example.test,evil@example.test",
        "Name <a@example.test>",
        "a@example.test\n",
        "a@example.test\t",
        "a@host:25",
        "@example.test",
        "a@bad..test",
        "a..b@example.test",
        "not-an-address",
        1,
    ],
)
async def test_ambiguous_cc_is_rejected_before_checks_or_transport(value):
    checker = Mock(has_consent=AsyncMock(return_value=True))
    backend = Mock(send=AsyncMock())
    message = mail(cc=[value])
    result = await NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    ).send(message)
    assert result.is_err()
    checker.has_consent.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recipient",
    [
        "a@example.test,",
        ",a@example.test",
        "a@example.test,,b@example.test",
        "evil@example.test\r\nBCC: x@example.test",
        '"a,b"@example.test',
    ],
)
async def test_invalid_to_fails_closed_even_without_consent_checker(recipient):
    backend = Mock(send=AsyncMock())
    result = await NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)]
    ).send(mail(to=recipient))
    assert result.is_err()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header", ["To", "CC", "Bcc", "resent-to", "Resent-Cc", "RESENT-BCC"]
)
async def test_recipient_routing_headers_rejected(header):
    backend = Mock(send=AsyncMock())
    checker = Mock(has_consent=AsyncMock(return_value=True))
    result = await NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    ).send(mail(headers={header: "other@example.test"}))
    assert result.is_err()
    checker.has_consent.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_during_later_consent_does_not_send():
    entered = asyncio.Event()

    async def check(**kwargs):
        if kwargs["recipient"] == "b@example.test":
            entered.set()
            await asyncio.Event().wait()
        return True

    backend = Mock(send=AsyncMock())
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], Mock(has_consent=AsyncMock(side_effect=check))
    )
    task = asyncio.create_task(dispatcher.send(mail()))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    backend.send.assert_not_awaited()


class MutableClock:
    def __init__(self):
        self.value = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self):
        return self.value

    def timestamp(self):
        return self.value.timestamp()

    def monotonic(self):
        return self.value.timestamp()

    def time(self):
        return self.value.timestamp()


@pytest.mark.asyncio
async def test_sql_worker_rechecks_all_recipients_after_denial(tmp_path):
    db = SQLiteProvider(str(tmp_path / "consent.sqlite"))
    await db.connect()
    timer = MutableClock()
    allowed = {"a@example.test"}

    async def check(**kwargs):
        return kwargs["recipient"] in allowed

    backend = Mock(send=AsyncMock(return_value=Ok("sent")))
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], Mock(has_consent=AsyncMock(side_effect=check))
    )
    try:
        with clock.use(timer):
            store = SqlDeliveryStore(db)
            key = await store.create_pending(
                mail(to="a@example.test", bcc=["b@example.test"])
            )
            assert await flush_retries(store, dispatcher, base_delay=10) == 0
            assert (await store.get_delivery(key)).status == DeliveryStatus.RETRYING
            backend.send.assert_not_awaited()
            allowed.add("b@example.test")
            timer.value += timedelta(seconds=10)
            assert (
                await flush_retries(SqlDeliveryStore(db), dispatcher, base_delay=10)
                == 1
            )
            assert (await store.get_delivery(key)).status == DeliveryStatus.DELIVERED
            assert backend.send.await_args.args[0].bcc == ["b@example.test"]
    finally:
        await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options", [None, [], {"cc": "bad@example.test"}, {"bcc": [None]}, {"headers": []}]
)
async def test_malformed_options_never_reach_channel_or_checker(options):
    backend = Mock(send=AsyncMock())
    checker = Mock(has_consent=AsyncMock(return_value=True))
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    )
    result = await dispatcher.send(
        DeliveryMessage("email", "a@example.test", "s", "b", {"email": options})
    )
    assert result.is_err()
    checker.has_consent.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_later_consent_error_is_redacted_and_prevents_send():
    checker = Mock(
        has_consent=AsyncMock(
            side_effect=[True, RuntimeError("private provider secret")]
        )
    )
    backend = Mock(send=AsyncMock())
    result = await NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    ).send(mail())
    assert result.is_err()
    assert "private" not in repr(result.unwrap_err())
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_mailboxes_are_all_checked():
    checker = Mock(has_consent=AsyncMock(return_value=True))
    backend = Mock(send=AsyncMock(return_value=Ok("sent")))
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker
    )
    result = await dispatcher.send(
        mail(to="a@example.test,a@example.test", cc=["a@example.test"])
    )
    assert result.is_ok()
    assert checker.has_consent.await_count == 3
    assert backend.send.await_args.args[0].to == ["a@example.test", "a@example.test"]
