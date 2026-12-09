"""Strict mapping of a durable email envelope to the backend message."""

from quadkit.contracts.mailer import EmailMessage
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery._email_recipients import email_recipients

_OPTIONS = {"html_body", "from_email", "from_name", "reply_to", "cc", "bcc", "headers"}
_OPTIONAL_STRINGS = ("html_body", "from_email", "from_name", "reply_to")


def delivery_email(message: DeliveryMessage) -> EmailMessage:
    """Validate every supported option and construct the exact channel message."""
    to, cc, bcc = email_recipients(message)
    options = message.metadata.get("email", {})
    if any(key not in _OPTIONS for key in options):
        raise ValueError("unsupported email option")
    if (
        type(message.subject) is not str
        or not message.subject
        or type(message.body) is not str
    ):
        raise ValueError("email requires a subject and string body")
    if any(
        options.get(key) is not None and type(options[key]) is not str
        for key in _OPTIONAL_STRINGS
    ):
        raise ValueError("invalid email option")
    headers = options.get("headers", {})
    if any(type(value) is not str for value in headers.values()):
        raise ValueError("invalid email headers")
    return EmailMessage(
        to=to,
        subject=message.subject,
        body=message.body,
        html_body=options.get("html_body"),
        from_email=options.get("from_email"),
        from_name=options.get("from_name"),
        reply_to=options.get("reply_to"),
        cc=cc,
        bcc=bcc,
        headers=dict(headers),
    )
