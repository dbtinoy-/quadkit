"""Free-text secret scrubbing for CLI user output.

Command handlers echo exception text so operators can see *why* something
failed (missing file, refused connection, bad YAML). That text occasionally
carries secrets — a DSN with an embedded password, a ``token=...`` fragment
from a provider error, a bearer token pasted into config. Terminal output
ends up in CI logs, so every ``{e}`` interpolated into user output passes
through :func:`scrub_text` first.

The policy (see ``docs/SECURITY.md``): actionable summary by default, the
scrubbed cause inline, full tracebacks only under ``--debug``.
"""

from __future__ import annotations

import re

#: ``postgres://user:password@host/db`` -> ``postgres://user:<redacted>@host/db``.
_DSN_PASSWORD = re.compile(r"(://[^/:@\s]+:)[^@\s]+(@)")

#: ``password=...`` / ``token: ...`` style fragments, quoted or bare.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"client[_-]?secret|auth[_-]?token)\b(\s*[=:]\s*)(['\"]?)([^\s'\",}\]]+)"
)

#: ``Bearer <token>`` / ``Basic <creds>`` headers.
_AUTH_SCHEME = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9\-._~+/=]+)")

_REDACTED = "<redacted>"


def scrub_text(text: str) -> str:
    """Return *text* with embedded secrets replaced by ``<redacted>``.

    Pass-through for text without secret patterns (paths, hostnames,
    ports, reason phrases survive untouched).

    Args:
        text: The message or exception text to scrub.

    Returns:
        The scrubbed text.
    """
    scrubbed = _DSN_PASSWORD.sub(rf"\1{_REDACTED}\2", text)
    scrubbed = _SECRET_ASSIGNMENT.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{_REDACTED}", scrubbed
    )
    return _AUTH_SCHEME.sub(rf"\1 {_REDACTED}", scrubbed)


__all__ = ["scrub_text"]
