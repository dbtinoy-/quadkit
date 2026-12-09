"""Delivery-log redaction contract.

Success/failure logs may carry routing metadata (provider, message id,
recipient hints) but never full recipient identifiers and never message
content. These tests pin the redacted shape per backend by recording the
module loggers' calls, plus the hint helpers' edges.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager, ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException

from quadkit.contracts.mailer.types import EmailMessage
from quadkit.contracts.notification.types import PushMessage, SMSMessage
from quadkit.notification._redact import (
    clip,
    device_token_prefix,
    email_hint,
    phone_hint,
)
from quadkit.notification.backends.push.fcm import FCMPush
from quadkit.notification.backends.push.web_push import WebPushChannel
from quadkit.notification.backends.slack.slack_notifier import (
    SlackMessage,
    SlackNotifier,
)
from quadkit.notification.backends.sms.whatsapp import WhatsAppBackend
from quadkit.notification.inbox.memory import InMemoryInboxStore
from quadkit.notification.inbox.service import InboxService
from quadkit.notification.mailer.smtp_mailer import SMTPMailer


class _RecordingLogger:
    """Stand-in for a module logger that records structlog-style calls."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **kwargs: Any) -> None:
            self.records.append({"event": event, "log_level": level, **kwargs})

        return record


@contextmanager
def _capture(modules: list[str]) -> Iterator[list[dict[str, Any]]]:
    """Record delivery-log calls for the named backend modules.

    This patches the module loggers instead of using
    ``structlog.testing.capture_logs``: any test that boots an
    ``Application`` reconfigures structlog with a new processor list,
    and loggers first resolved inside that window stay bound to it
    (``cache_logger_on_first_use``), so a global capture silently misses
    their records depending on test order. Patching the call site is
    order-proof.
    """
    recorder = _RecordingLogger()
    with ExitStack() as stack:
        for dotted in modules:
            stack.enter_context(patch(f"{dotted}.logger", recorder))
        yield recorder.records


def _aiohttp_post_session(status: int, json_body: dict) -> MagicMock:
    """Build a mock aiohttp.ClientSession context manager for POST."""
    mock_resp = MagicMock()
    mock_resp.status = status
    mock_resp.json = AsyncMock(return_value=json_body)
    mock_cm = MagicMock(
        __aenter__=AsyncMock(return_value=mock_resp),
        __aexit__=AsyncMock(return_value=False),
    )
    return MagicMock(
        __aenter__=AsyncMock(
            return_value=MagicMock(post=MagicMock(return_value=mock_cm))
        ),
        __aexit__=AsyncMock(return_value=False),
    )


def _httpx_client(status_code: int, json_body: dict) -> MagicMock:
    """Build a mock httpx.AsyncClient context manager."""
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.json = MagicMock(return_value=json_body)
    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return mock_client


def _sent_event(logs: list, event: str) -> dict:
    """Return the single captured record for a delivery event name."""
    matches = [entry for entry in logs if entry.get("event") == event]
    assert len(matches) == 1
    return matches[0]


class TestHintHelpers:
    def test_device_token_prefix_keeps_eight(self) -> None:
        assert device_token_prefix("device-token-abcdef") == "device-t"

    def test_phone_hint_masks_to_last_four(self) -> None:
        assert phone_hint("+15551234567") == "***4567"

    def test_phone_hint_short_number_fully_masked(self) -> None:
        assert phone_hint("123") == "***"

    def test_email_hint_keeps_prefix_and_domain(self) -> None:
        assert email_hint("recipient@example.com") == "re***@example.com"

    def test_email_hint_without_domain_keeps_short_prefix(self) -> None:
        assert email_hint("not-an-address") == "not-an-a"

    def test_clip_none_stays_none(self) -> None:
        assert clip(None) is None

    def test_clip_truncates_long_bodies(self) -> None:
        assert clip("S" * 600) == "S" * 500

    def test_clip_stringifies_non_strings(self) -> None:
        assert clip({"error": "nope"}) == "{'error': 'nope'}"


class TestBackendLogRedaction:
    async def test_fcm_logs_token_prefixes_not_tokens(self) -> None:
        """fcm_sent must not carry full device tokens (APNs logs prefixes)."""
        token = "fcm-device-token-secret"
        session = _aiohttp_post_session(
            200, {"results": [{"message_id": "m"}], "success": 1, "failure": 0}
        )
        with (
            _capture(["quadkit.notification.backends.push.fcm"]) as logs,
            patch("aiohttp.ClientSession", return_value=session),
        ):
            result = await FCMPush(server_key="k").send(
                PushMessage(to=[token], title="T", body="B")
            )
        assert result.is_ok()
        record = _sent_event(logs, "fcm_sent")
        assert token not in str(record)
        assert record["to"] == [token[:8]]

    async def test_whatsapp_twilio_masks_recipients(self) -> None:
        """whatsapp.twilio_sent must not carry full phone numbers."""
        number = "+15557654321"
        session = _aiohttp_post_session(201, {"sid": "SM1"})
        backend = WhatsAppBackend(
            provider="twilio",
            account_sid="AC",
            auth_token="tok",
            from_number="+15550000000",
        )
        with (
            _capture(["quadkit.notification.backends.sms.whatsapp"]) as logs,
            patch("aiohttp.ClientSession", return_value=session),
        ):
            result = await backend.send(
                SMSMessage(to=[number], body="otp body")
            )
        assert result.is_ok()
        record = _sent_event(logs, "whatsapp.twilio_sent")
        assert number not in str(record)
        assert record["to"] == ["***4321"]

    async def test_whatsapp_meta_masks_recipients(self) -> None:
        """whatsapp.meta_sent must not carry full phone numbers."""
        number = "+15559876543"
        client = _httpx_client(200, {"messages": [{"id": "wamid.1"}]})
        backend = WhatsAppBackend(
            provider="meta", access_token="tok", phone_number_id="42"
        )
        with (
            _capture(["quadkit.notification.backends.sms.whatsapp"]) as logs,
            patch("httpx.AsyncClient", return_value=client),
        ):
            result = await backend.send(
                SMSMessage(to=[number], body="otp body")
            )
        assert result.is_ok()
        record = _sent_event(logs, "whatsapp.meta_sent")
        assert number not in str(record)
        assert record["to"] == ["***6543"]

    async def test_smtp_logs_hints_not_addresses_or_subject(self) -> None:
        """smtp_sent carries recipient hints; subject is content, not metadata."""
        address = "recipient@example.com"
        subject = "Your invoice INV-7788 is ready"
        message = EmailMessage(to=[address], subject=subject, body="B")
        mailer = SMTPMailer(host="smtp.example.com", port=587)
        mock_smtp = MagicMock()
        mock_smtp.__enter__ = MagicMock(return_value=mock_smtp)
        mock_smtp.__exit__ = MagicMock(return_value=False)
        with (
            _capture(["quadkit.notification.mailer.smtp_mailer"]) as logs,
            patch("smtplib.SMTP", return_value=mock_smtp),
        ):
            result = await mailer.send(message)
        assert result.is_ok()
        record = _sent_event(logs, "smtp_sent")
        assert address not in str(record)
        assert subject not in str(record)
        assert "subject" not in record
        assert record["to"] == ["re***@example.com"]

    async def test_slack_webhook_logs_id_not_text(self) -> None:
        """slack.webhook_sent correlates by message id, not message text."""
        text = "deploy finished: database password rotated successfully"
        client = _httpx_client(200, {})
        client.post.return_value.text = "ok"
        notifier = SlackNotifier(webhook_url="https://hooks.slack.test/x")
        with (
            _capture(["quadkit.notification.backends.slack.slack_notifier"]) as logs,
            patch("httpx.AsyncClient", return_value=client),
        ):
            result = await notifier.send(SlackMessage(text))
        assert result.is_ok()
        record = _sent_event(logs, "slack.webhook_sent")
        assert text not in str(record)
        assert "text_preview" not in record
        assert record["message_id"] == result.unwrap().message_id

    async def test_slack_bot_logs_id_not_text(self) -> None:
        """slack.bot_sent correlates by message id, not message text."""
        text = "on-call rotation updated for the payments team"
        mock_sdk_client = MagicMock()
        mock_sdk_client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "123.456"}
        )
        mock_module = MagicMock()
        mock_module.AsyncWebClient = MagicMock(return_value=mock_sdk_client)
        notifier = SlackNotifier(
            bot_token="xoxb-test", default_channel="#alerts"
        )
        with (
            _capture(["quadkit.notification.backends.slack.slack_notifier"]) as logs,
            patch.dict(
                "sys.modules",
                {
                    "slack_sdk": MagicMock(),
                    "slack_sdk.web": MagicMock(),
                    "slack_sdk.web.async_client": mock_module,
                },
            ),
        ):
            result = await notifier.send(SlackMessage(text))
        assert result.is_ok()
        record = _sent_event(logs, "slack.bot_sent")
        assert text not in str(record)
        assert "text_preview" not in record
        assert record["message_id"] == result.unwrap().message_id

    async def test_webpush_failure_response_is_capped(self) -> None:
        """webpush_send_failed caps provider bodies at 500 characters."""
        key = ec.generate_private_key(ec.SECP256R1())
        channel = WebPushChannel(
            vapid_private_key=key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
            vapid_public_key=base64.urlsafe_b64encode(
                key.public_key().public_bytes(
                    serialization.Encoding.X962,
                    serialization.PublicFormat.UncompressedPoint,
                )
            )
            .rstrip(b"=")
            .decode(),
            vapid_claims_subject="mailto:test@example.com",
        )
        exc = WebPushException("410 Gone")
        exc.response_body = "S" * 600  # synthetic provider blob
        secret_tail = "s3cr3t-" * 12
        message = PushMessage(
            to=[f"https://push.example.com/endpoint-{secret_tail}"],
            title="T",
            body="B",
            data={"keys": {"p256dh": "x", "auth": "y"}},
        )
        with (
            _capture(["quadkit.notification.backends.push.web_push"]) as logs,
            patch(
                "quadkit.notification.backends.push.web_push.webpush",
                side_effect=exc,
            ),
        ):
            result = await channel.send(message)
        assert result.is_err()
        record = _sent_event(logs, "webpush_send_failed")
        assert record["response"] == "S" * 500
        assert secret_tail not in str(record)

    async def test_webpush_failure_without_body_logs_null(self) -> None:
        """Real pywebpush failures carry no response_body; the log stays null."""
        key = ec.generate_private_key(ec.SECP256R1())
        channel = WebPushChannel(
            vapid_private_key=key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
            vapid_public_key=base64.urlsafe_b64encode(
                key.public_key().public_bytes(
                    serialization.Encoding.X962,
                    serialization.PublicFormat.UncompressedPoint,
                )
            )
            .rstrip(b"=")
            .decode(),
            vapid_claims_subject="mailto:test@example.com",
        )
        exc = WebPushException(
            "410 Gone", response=SimpleNamespace(status_code=410, text="gone")
        )
        message = PushMessage(
            to=["https://push.example.com/abc"], title="T", body="B"
        )
        with (
            _capture(["quadkit.notification.backends.push.web_push"]) as logs,
            patch(
                "quadkit.notification.backends.push.web_push.webpush",
                side_effect=exc,
            ),
        ):
            result = await channel.send(message)
        assert result.is_err()
        assert _sent_event(logs, "webpush_send_failed")["response"] is None

    async def test_inbox_sent_logs_ids_not_title(self) -> None:
        """inbox.sent identifies the message; the title is content."""
        service = InboxService(store=InMemoryInboxStore())
        title = "Your lab results are ready"
        with _capture(["quadkit.notification.inbox.service"]) as logs:
            await service.send(
                user_id="user-1", title=title, body="Log in to view."
            )
        record = _sent_event(logs, "inbox.sent")
        assert title not in str(record)
        assert "title" not in record
