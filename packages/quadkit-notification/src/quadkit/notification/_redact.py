"""Recipient-hint redaction for notification delivery logs.

Success/failure logs carry routing metadata — which provider, which
message, which recipient class — never full recipient identifiers and
never message content. These helpers produce short, non-reversible hints:
enough to correlate a log line with a delivery record, useless for
contacting the recipient or reading the message.
"""

from __future__ import annotations


def device_token_prefix(token: str, length: int = 8) -> str:
    """Return the first ``length`` characters of a push/device token."""
    return token[:length]


def phone_hint(phone: str) -> str:
    """Mask a phone number down to its last four characters."""
    stripped = phone.strip()
    return "***" + stripped[-4:] if len(stripped) >= 4 else "***"


def email_hint(email: str) -> str:
    """Keep a local-part prefix and the full domain (``jo***@example.com``).

    Values without a domain are opaque identifiers, not addresses, so only
    a short prefix is kept.
    """
    local, sep, domain = email.strip().partition("@")
    if not sep or not domain:
        return email.strip()[:8]
    return f"{local[:2]}***@{domain}"


def clip(value: object, limit: int = 500) -> str | None:
    """Cap a provider-supplied blob (error bodies) for log lines."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text[:limit]
