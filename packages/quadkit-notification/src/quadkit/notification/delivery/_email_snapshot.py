"""Snapshot the supported retryable mail envelope before asynchronous work."""

from quadkit.contracts.mailer import EmailMessage
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery._email_message import delivery_email


def snapshot_retry_email(message: EmailMessage) -> EmailMessage:
    """Detach mutable mail fields; reject fields the durable envelope cannot replay."""
    if type(message) is not EmailMessage:
        raise TypeError("retry mail requires an EmailMessage")
    if type(message.attachments) is not list or message.attachments:
        raise ValueError("retry mail does not support attachments")
    if any(type(value) is not str for value in (message.subject, message.body)):
        raise TypeError("retry mail subject and body must be strings")
    if any(
        value is not None and type(value) is not str
        for value in (
            message.html_body,
            message.from_email,
            message.from_name,
            message.reply_to,
        )
    ):
        raise TypeError("retry mail options must be strings or None")
    for recipients in (message.to, message.cc, message.bcc):
        if type(recipients) is not list or any(
            type(item) is not str for item in recipients
        ):
            raise TypeError("retry mail recipients must be lists of strings")
    if type(message.headers) is not dict or any(
        type(key) is not str or type(value) is not str
        for key, value in message.headers.items()
    ):
        raise TypeError("retry mail headers must be a dictionary of strings")
    return delivery_email(
        DeliveryMessage(
            channel="email",
            recipient=", ".join(message.to),
            subject=message.subject,
            body=message.body,
            metadata={
                "email": {
                    "html_body": message.html_body,
                    "from_email": message.from_email,
                    "from_name": message.from_name,
                    "reply_to": message.reply_to,
                    "cc": list(message.cc),
                    "bcc": list(message.bcc),
                    "headers": dict(message.headers),
                }
            },
        )
    )
