"""Optional-dependency contract: minimal base, helpful extra pointers.

The base install carries the inbox, dispatcher, durable outbox and
console/SMTP mailers only. Every network transport, HTTP surface and the
CLI live behind extras: calling them without the extra raises
``ImportError`` naming the exact extra — except health checks, which
report UNHEALTHY instead of raising.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from quadkit.contracts.core import HealthStatus
from quadkit.contracts.mailer.types import EmailMessage
from quadkit.contracts.notification.types import PushMessage, SMSMessage
from quadkit.notification.backends.push.apns import APNsPush
from quadkit.notification.backends.push.fcm import FCMPush
from quadkit.notification.backends.slack.slack_notifier import (
    SlackMessage,
    SlackNotifier,
)
from quadkit.notification.backends.sms.twilio import TwilioSMS
from quadkit.notification.backends.sms.whatsapp import WhatsAppBackend
from quadkit.notification.mailer.sendgrid_mailer import SendGridMailer


def _block(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Make each module name unimportable for one test.

    A ``None`` entry in ``sys.modules`` turns ``import name`` into
    ``ImportError``, which is exactly what a missing extra looks like.
    """
    for name in names:
        monkeypatch.setitem(sys.modules, name, None)


class TestMissingTransportErrors:
    async def test_fcm_send_names_fcm_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        with pytest.raises(ImportError, match=r"notification\[fcm\]"):
            await FCMPush(server_key="k").send(
                PushMessage(to=["t"], title="T", body="B")
            )

    async def test_fcm_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        result = await FCMPush(server_key="k").health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_twilio_send_names_twilio_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        backend = TwilioSMS(
            account_sid="AC", auth_token="tok", from_number="+1000"
        )
        with pytest.raises(ImportError, match=r"notification\[twilio\]"):
            await backend.send(SMSMessage(to=["+1001"], body="B"))

    async def test_twilio_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        backend = TwilioSMS(
            account_sid="AC", auth_token="tok", from_number="+1000"
        )
        result = await backend.health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_whatsapp_twilio_send_names_whatsapp_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        backend = WhatsAppBackend(
            provider="twilio",
            account_sid="AC",
            auth_token="tok",
            from_number="+1000",
        )
        with pytest.raises(ImportError, match=r"notification\[whatsapp\]"):
            await backend.send(SMSMessage(to=["+1001"], body="B"))

    async def test_whatsapp_twilio_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        backend = WhatsAppBackend(
            provider="twilio",
            account_sid="AC",
            auth_token="tok",
            from_number="+1000",
        )
        result = await backend.health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_whatsapp_meta_send_names_whatsapp_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "httpx")
        backend = WhatsAppBackend(
            provider="meta", access_token="tok", phone_number_id="42"
        )
        with pytest.raises(ImportError, match=r"notification\[whatsapp\]"):
            await backend.send(SMSMessage(to=["+1001"], body="B"))

    async def test_whatsapp_meta_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "httpx")
        backend = WhatsAppBackend(
            provider="meta", access_token="tok", phone_number_id="42"
        )
        result = await backend.health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_sendgrid_send_names_sendgrid_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        with pytest.raises(ImportError, match=r"notification\[sendgrid\]"):
            await SendGridMailer(api_key="k").send(
                _email_to("a@example.com")
            )

    async def test_sendgrid_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "aiohttp")
        result = await SendGridMailer(api_key="k").health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_apns_send_names_apns_extra_without_httpx(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "httpx")
        with pytest.raises(ImportError, match=r"notification\[apns\]"):
            await _apns().send(
                PushMessage(to=["tok"], title="T", body="B")
            )

    async def test_apns_send_names_apns_extra_without_jwt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "jwt")
        with pytest.raises(ImportError, match=r"notification\[apns\]"):
            await _apns().send(
                PushMessage(to=["tok"], title="T", body="B")
            )

    async def test_apns_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "httpx")
        result = await _apns().health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_slack_webhook_send_names_slack_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "httpx")
        notifier = SlackNotifier(webhook_url="https://hooks.slack.test/x")
        with pytest.raises(ImportError, match=r"notification\[slack\]"):
            await notifier.send(SlackMessage("hello"))

    async def test_slack_webhook_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "httpx")
        notifier = SlackNotifier(webhook_url="https://hooks.slack.test/x")
        result = await notifier.health_check()
        assert result.status is HealthStatus.UNHEALTHY

    async def test_slack_bot_send_names_slack_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "slack_sdk", "slack_sdk.web.async_client")
        notifier = SlackNotifier(bot_token="xoxb-test", default_channel="#a")
        with pytest.raises(ImportError, match=r"notification\[slack\]"):
            await notifier.send(SlackMessage("hello"))

    async def test_slack_bot_health_is_unhealthy_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "slack_sdk", "slack_sdk.web.async_client")
        notifier = SlackNotifier(bot_token="xoxb-test", default_channel="#a")
        result = await notifier.health_check()
        assert result.status is HealthStatus.UNHEALTHY


def _apns() -> APNsPush:
    """Build an APNs backend with dummy credentials (never dialed)."""
    return APNsPush(
        team_id="T",
        key_id="K",
        apns_auth_key="key",
        bundle_id="com.example.app",
    )


def _email_to(address: str) -> EmailMessage:
    """Build a minimal email message."""
    return EmailMessage(to=[address], subject="S", body="B")


def _run_snippet(code: str) -> None:
    """Run one snippet in a fresh interpreter; fail loudly on error."""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr


_CORE_SNIPPET = """
import asyncio
import sys

for name in (
    "aiohttp", "cryptography", "httpx", "jwt", "py_vapid", "pywebpush",
    "slack_sdk", "starlette", "typer",
):
    sys.modules[name] = None

import quadkit.notification as root

assert "NotificationDeliveryDispatcher" in root.__all__

from quadkit.contracts.mailer import MessageDeliveryReceipt
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification import (
    InboxService,
    MemoryDeliveryStore,
    NotificationConfig,
    NotificationDeliveryDispatcher,
)
from quadkit.notification.cli.contributor import NotificationCliContributor
from quadkit.notification.inbox.memory import InMemoryInboxStore
from quadkit.notification.inbox.module import InboxModule
from quadkit.notification.mailer.console_mailer import ConsoleMailer
from quadkit.notification.mailer.module import MailerModule
from quadkit.notification.mailer.smtp_mailer import SMTPMailer
from quadkit.result import Ok


class FakeChannel:
    channel = "fake"

    async def send(self, message):
        return Ok(
            MessageDeliveryReceipt(
                message_id="m", backend="fake", channel="fake"
            )
        )


async def main() -> None:
    dispatcher = NotificationDeliveryDispatcher([FakeChannel()])
    result = await dispatcher.send(
        DeliveryMessage(channel="fake", recipient="r", body="b")
    )
    assert result.is_ok(), result
    store = MemoryDeliveryStore()
    delivery_id = await store.create_pending(
        DeliveryMessage(
            channel="fake", recipient="r", body="b", idempotency_key="k"
        )
    )
    assert delivery_id
    inbox = InboxService(store=InMemoryInboxStore())
    message = await inbox.send(user_id="u", title="t", body="b")
    assert message.id
    assert NotificationConfig()
    assert ConsoleMailer()
    assert SMTPMailer(host="smtp.example.com")
    assert NotificationCliContributor()


asyncio.run(main())
print("core-minimal ok")
"""

_MISSING_HTTP_SNIPPET = """
import sys

sys.modules["starlette"] = None

for module in (
    "quadkit.notification.inbox.http",
    "quadkit.notification.admin.handlers.inbox",
    "quadkit.notification.admin.contributor",
):
    try:
        __import__(module)
    except ImportError as exc:
        assert "quadkit-notification[http]" in str(exc), str(exc)
    else:
        raise AssertionError(f"{module} imported without starlette")

# The CLI contributor needs no web framework and keeps loading.
from quadkit.notification.cli.contributor import NotificationCliContributor

assert NotificationCliContributor()
print("missing-http ok")
"""

_MISSING_CLI_SNIPPET = """
import sys

sys.modules["typer"] = None

try:
    __import__("quadkit.notification.cli.commands")
except ImportError as exc:
    assert "quadkit-notification[cli]" in str(exc), str(exc)
else:
    raise AssertionError("cli.commands imported without typer")

from quadkit.notification.cli.contributor import NotificationCliContributor

assert NotificationCliContributor()
print("missing-cli ok")
"""

_MISSING_WEBPUSH_SNIPPET = """
import asyncio
import sys

sys.modules["pywebpush"] = None

from quadkit.contracts.notification.types import PushMessage
from quadkit.notification.backends.push.web_push import WebPushChannel

channel = WebPushChannel(
    vapid_private_key="k",
    vapid_public_key="p",
    vapid_claims_subject="mailto:a@example.com",
)


async def main() -> None:
    try:
        await channel.send(
            PushMessage(to=["https://push.example.com/e"], title="T", body="B")
        )
    except ImportError as exc:
        assert "quadkit-notification[web-push]" in str(exc), str(exc)
    else:
        raise AssertionError("web-push send worked without pywebpush")


asyncio.run(main())
print("missing-webpush ok")
"""


class TestMinimalBaseInstall:
    def test_core_surface_works_without_any_extra(self) -> None:
        """Inbox, dispatcher, outbox, console/SMTP mailers need no extras."""
        _run_snippet(_CORE_SNIPPET)

    def test_missing_starlette_points_at_http_extra(self) -> None:
        _run_snippet(_MISSING_HTTP_SNIPPET)

    def test_missing_typer_points_at_cli_extra(self) -> None:
        _run_snippet(_MISSING_CLI_SNIPPET)

    def test_missing_pywebpush_points_at_web_push_extra(self) -> None:
        _run_snippet(_MISSING_WEBPUSH_SNIPPET)
