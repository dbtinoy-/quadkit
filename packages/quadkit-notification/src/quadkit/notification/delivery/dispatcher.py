"""Channel registry and dispatcher for durable notification deliveries."""

from __future__ import annotations

from collections.abc import Iterable

from quadkit.contracts.mailer import MessageDeliveryReceipt
from quadkit.contracts.notification.errors import NotificationError
from quadkit.contracts.notification.protocols import (
    DeliveryChannelProtocol,
    NotificationConsentProtocol,
)
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery._email_message import delivery_email
from quadkit.notification.delivery._snapshot import snapshot_message
from quadkit.notification.delivery.mailer_channel import MailerDeliveryChannel
from quadkit.result import Err, Result


class NotificationDeliveryDispatcher:
    """Route queued messages through one registered channel implementation."""

    def __init__(
        self,
        channels: Iterable[DeliveryChannelProtocol],
        consent_checker: NotificationConsentProtocol | None = None,
    ) -> None:
        """Build an immutable channel lookup from its injected implementations.

        Args:
            channels: Concrete delivery channels, keyed by their ``channel``.
            consent_checker: Optional consent gate; when provided, delivery is
                denied unless the checker returns exactly True. Checker exceptions
                are converted to a redacted denial.

        Raises:
            ValueError: If a channel name is empty or registered twice.
        """
        channel_map: dict[str, DeliveryChannelProtocol] = {}
        for channel in channels:
            name = channel.channel.strip().lower()
            if not name:
                raise ValueError("delivery channel names must not be empty")
            if name in channel_map:
                raise ValueError(f"duplicate delivery channel: {name}")
            channel_map[name] = channel
        self._channels = channel_map
        self._consent_checker = consent_checker

    async def send(
        self, message: DeliveryMessage
    ) -> Result[MessageDeliveryReceipt, NotificationError]:
        """Dispatch a message or return a typed unknown-channel failure."""
        try:
            message = snapshot_message(message)
            topic = message.metadata.get("topic")
            if topic is not None and type(topic) is not str:
                raise ValueError("delivery topic must be a string")
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return Err(
                NotificationError(
                    "Notification delivery denied: invalid delivery metadata",
                    channel="dispatcher",
                    backend="dispatcher",
                )
            )
        channel = self._channels.get(message.channel)
        if channel is None:
            return Err(
                NotificationError(
                    f"No delivery channel is registered for {message.channel!r}",
                    channel=message.channel,
                    backend="dispatcher",
                )
            )
        consent_checker = self._consent_checker
        if consent_checker is not None:
            if isinstance(channel, MailerDeliveryChannel):
                try:
                    email = delivery_email(message)
                except (TypeError, ValueError, AttributeError):
                    return Err(
                        NotificationError(
                            "Notification delivery denied: invalid email recipients",
                            channel=message.channel,
                            backend="dispatcher",
                        )
                    )
                recipients = [*email.to, *email.cc, *email.bcc]
            else:
                recipients = [message.recipient]
            for recipient in recipients:
                try:
                    allowed = await consent_checker.has_consent(
                        channel=message.channel, recipient=recipient, topic=topic
                    )
                except Exception:  # noqa: BLE001 — consent provider is an untrusted boundary
                    return Err(
                        NotificationError(
                            "Notification delivery denied: consent check failed",
                            channel=message.channel,
                            backend="dispatcher",
                        )
                    )
                if allowed is not True:
                    return Err(
                        NotificationError(
                            "Notification delivery denied: consent not granted",
                            channel=message.channel,
                            backend="dispatcher",
                        )
                    )
        return await channel.send(message)


__all__ = ["NotificationDeliveryDispatcher"]
