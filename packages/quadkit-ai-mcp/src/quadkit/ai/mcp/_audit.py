"""Audit redaction helpers for MCP.

MCP handlers/transports/connectors must not emit secrets, credentials, raw
tool arguments, raw tool results, prompt/resource bodies, or full exception
messages into logs/audit events. This module provides a small contract helper
for safe audit-field construction.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_SENSITIVE_KEY_PARTS = (
    "authorization",
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "credential",
    "cookie",
    "session",
    "private_key",
)

_REDACTED = "[REDACTED]"
_MAX_VALUE_LEN = 256


def _is_sensitive_key(key: str) -> bool:
    k = key.lower()
    return any(part in k for part in _SENSITIVE_KEY_PARTS)


def redact_audit_value(value: Any, *, max_len: int = _MAX_VALUE_LEN) -> Any:
    """Return a redacted/truncated representation safe for audit logs."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > max_len:
            return value[:max_len] + "...[TRUNCATED]"
        return value
    if isinstance(value, Mapping):
        return redact_audit_mapping(value, max_len=max_len)
    if isinstance(value, (list, tuple)):
        return [redact_audit_value(v, max_len=max_len) for v in value[:20]]
    type_name = type(value).__name__
    return f"<{type_name}>"


def redact_audit_mapping(
    mapping: Mapping[str, Any], *, max_len: int = _MAX_VALUE_LEN
) -> dict[str, Any]:
    """Redact sensitive keys and truncate values for safe audit logging."""
    redacted: dict[str, Any] = {}
    for key, value in mapping.items():
        key_str = str(key)
        if _is_sensitive_key(key_str):
            redacted[key_str] = _REDACTED
        else:
            redacted[key_str] = redact_audit_value(value, max_len=max_len)
    return redacted
