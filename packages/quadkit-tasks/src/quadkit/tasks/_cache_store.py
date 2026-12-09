"""Strict, redacted cache-backend result handling for task stores."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Ok


async def cache_call(operation: Awaitable[Any]) -> Any:
    """Return the value from Ok; failures and malformed results are unknown."""
    try:
        result = await operation
        if isinstance(result, Ok):
            return result.unwrap()
    except Exception:  # noqa: BLE001 — cache writes can succeed before an error
        pass
    # Outside the handler: neither the message nor __context__ contains a
    # backend exception (which may include credentials or serialized payloads).
    raise TaskQueueError("Task cache operation outcome is unknown")


def require_none(value: Any) -> None:
    """Enforce the cache write acknowledgement contract."""
    if value is not None:
        raise TaskQueueError("Task cache operation outcome is unknown")


def require_bool(value: Any) -> bool:
    """Enforce the cache deletion acknowledgement contract."""
    if type(value) is not bool:
        raise TaskQueueError("Task cache operation outcome is unknown")
    return value
