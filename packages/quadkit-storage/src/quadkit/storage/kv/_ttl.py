"""Shared validation for local KV expiration settings."""

from __future__ import annotations


def validate_ttl(ttl: int | None) -> None:
    """Reject ambiguous invalid TTLs before a write can alter an entry."""
    if ttl is not None and (type(ttl) is not int or not 0 < ttl <= 2_147_483_647):
        raise ValueError("ttl must be None or a positive integer up to 2147483647")
