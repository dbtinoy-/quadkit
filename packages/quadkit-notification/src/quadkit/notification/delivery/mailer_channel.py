"""Adapter from the durable outbox envelope to ``MailerProtocol``."""

from __future__ import annotations

from quadkit.contracts.mailer import (
    MailerProtocol,
    MessageDeliveryReceipt,
)
from quadkit.contracts.notification.errors import NotificationError
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.logging import safe_error_type
from quadkit.notification.delivery._email_message import delivery_email
from quadkit.result import Err, Ok, Result


class MailerDeliveryChannel:
    """Deliver queued email messages through the provider's raw mail backend."""

    channel = "email"

    def __init__(self, backend: MailerProtocol) -> None:
        """Initialize with the raw backend supplied by ``MailerDeliveryRuntime``."""
        self._backend = backend

    async def send(
        self, message: DeliveryMessage
    ) -> Result[MessageDeliveryReceipt, NotificationError]:
        """Map a queued envelope to ``EmailMessage`` and send it.

        Args:
            message: Channel-neutral outbox payload.

        Returns:
            The backend receipt on success or a notification-domain error.

        Raises:
            Exception: Infrastructure failures from the mail backend propagate
                to the framework worker, which schedules the retry.
        """
        try:
            email = delivery_email(message)
        except (TypeError, ValueError, AttributeError):
            return Err(
                NotificationError(
                    "Email delivery has invalid message or options",
                    channel="email",
                    backend="mailer",
                )
            )
        result = await self._backend.send(email)
        if result.is_ok():
            return Ok(result.unwrap())
        error = result.unwrap_err()
        return Err(
            NotificationError(
                "Email delivery failed",
                channel="email",
                backend="mailer",
                details={"error_type": safe_error_type(error)},
            )
        )


__all__ = ["MailerDeliveryChannel"]
