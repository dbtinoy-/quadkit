"""Shared sanitization for governance persistence failures."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import ParamSpec, TypeVar

from quadkit.ai.governance.exceptions import GovernancePersistenceError
from quadkit.logging import safe_error_type

_P = ParamSpec("_P")
_T = TypeVar("_T")


def sanitize_persistence_errors(
    function: Callable[_P, Awaitable[_T]],
) -> Callable[_P, Awaitable[_T]]:
    """Replace backend exception messages and tracebacks with exception types."""

    @wraps(function)
    async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await function(*args, **kwargs)
        except GovernancePersistenceError:
            raise
        except Exception as exc:  # noqa: BLE001 — backend errors may expose queries, keys, or URLs
            raise GovernancePersistenceError(
                f"Governance persistence operation failed ({safe_error_type(exc)})"
            ) from None

    return wrapped


__all__ = ["sanitize_persistence_errors"]
