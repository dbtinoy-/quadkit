"""Shared validation for notification retry admission."""

from datetime import timedelta
import math

from quadkit.primitives import clock


def nonnegative_integer(value: object) -> bool:
    return type(value) is int and value >= 0


def nonnegative_finite(value: object) -> bool:
    if not isinstance(value, (int, float)) or type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def positive_finite(value: object) -> bool:
    return nonnegative_finite(value) and value != 0


def representable_future(value: float) -> bool:
    """Ensure current timestamp arithmetic can represent the given duration."""
    try:
        clock.now() + timedelta(seconds=value)
    except (OverflowError, ValueError):
        return False
    return True
