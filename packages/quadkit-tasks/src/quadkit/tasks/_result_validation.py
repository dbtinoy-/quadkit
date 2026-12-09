"""Shared task-result timeout and TTL validation."""

from __future__ import annotations

import math
from typing import Any


def validate_ttl(ttl: int) -> None:
    if type(ttl) is not int or not 0 < ttl <= 2_147_483_647:
        raise ValueError("ttl must be a positive integer up to 2147483647")


def validate_wait(timeout: float, interval: float) -> None:
    for name, value, allow_zero in (
        ("timeout", timeout, True),
        ("poll_interval", interval, False),
    ):
        if not _finite_number(value) or value < 0 or (not allow_zero and value == 0):
            raise ValueError(
                f"{name} must be a {'nonnegative' if allow_zero else 'positive'} finite number"
            )


def _finite_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_limit(limit: int | None) -> None:
    """Validate result listing bounds consistently before backend access."""
    if limit is not None and type(limit) is not int:
        raise ValueError("limit must be an integer or None")
