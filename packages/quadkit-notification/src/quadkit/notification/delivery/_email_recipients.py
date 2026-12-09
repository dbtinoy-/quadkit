"""Conservative recipient parsing shared by consent and the built-in channel."""

from __future__ import annotations

import re

from quadkit.contracts.notification.types import DeliveryMessage

_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}\Z")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_ROUTING_HEADERS = {"to", "cc", "bcc", "resent-to", "resent-cc", "resent-bcc"}


def _address(value: object) -> str:
    if type(value) is not str:
        raise ValueError("invalid email recipient")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("invalid email recipient")
    address = value.strip(" ")
    if len(address) > 254 or address.count("@") != 1:
        raise ValueError("invalid email recipient")
    local, domain = address.rsplit("@", 1)
    if (
        not _LOCAL.fullmatch(local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or len(domain) > 253
        or not all(_LABEL.fullmatch(label) for label in domain.split("."))
    ):
        raise ValueError("invalid email recipient")
    return address


def email_recipients(
    message: DeliveryMessage,
) -> tuple[list[str], list[str], list[str]]:
    """Extract exact conservative mailbox tokens and reject routing headers."""
    options = message.metadata.get("email", {})
    if type(options) is not dict:
        raise ValueError("invalid email options")
    if "attachments" in options:
        raise ValueError("retry email attachments are unsupported")
    headers = options.get("headers", {})
    if type(headers) is not dict or any(
        type(key) is not str or key.lower() in _ROUTING_HEADERS for key in headers
    ):
        raise ValueError("invalid email headers")
    to = [_address(item) for item in message.recipient.split(",")]
    cc = options.get("cc", [])
    bcc = options.get("bcc", [])
    if type(cc) is not list or type(bcc) is not list:
        raise ValueError("invalid email recipients")
    return to, [_address(item) for item in cc], [_address(item) for item in bcc]
