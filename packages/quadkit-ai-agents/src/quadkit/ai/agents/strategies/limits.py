"""Constructor validation for strategy execution limits.

Every reasoning strategy bounds its loop (iterations, steps, delegations),
its per-call timeouts, and its retry/observation budgets — but the bounds
arrive as plain constructor arguments, bypassing the ``ge=`` guards on
``AgentConfig``. A zero or negative limit never crashes; it silently
misbehaves instead (``max_iterations=0`` returns "max iterations reached"
without doing anything; a negative timeout makes every call instantly
"time out"). These helpers fail fast at construction so a typo'd limit is
a ``ValueError`` at wiring time, not a mystery at runtime.

Exact-type checks (``type(value) is int``) deliberately reject bools:
``True`` is an ``int`` to ``isinstance`` but never a meaningful limit.
"""

from __future__ import annotations

import math

__all__ = ["non_negative_int", "positive_int", "positive_timeout"]


def positive_int(name: str, value: object) -> int:
    """Require a loop bound of at least 1 (iterations, steps, delegations, retries, chars)."""
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer (>= 1), got {value!r}")
    return value


def non_negative_int(name: str, value: object) -> int:
    """Require a count of at least 0. Only ``max_replans`` uses this: 0 is a meaningful "never replan"."""
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer (>= 0), got {value!r}")
    return value


def positive_timeout(name: str, value: object) -> float:
    """Require a finite timeout strictly greater than zero seconds."""
    # isinstance narrows for mypy where `type() is` over a tuple does not;
    # the explicit bool rejection keeps `True` from passing as 1 second.
    if type(value) is bool or not isinstance(value, (int, float)):
        raise ValueError(
            f"{name} must be a finite number of seconds > 0, got {value!r}"
        )
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{name} must be a finite number of seconds > 0, got {value!r}"
        )
    return float(value)
