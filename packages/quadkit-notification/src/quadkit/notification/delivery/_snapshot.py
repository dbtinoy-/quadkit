"""Isolated JSON delivery intent snapshots for local storage and dispatch."""

from __future__ import annotations

import math
from typing import Any, cast

from quadkit.contracts.notification.types import DeliveryMessage


def snapshot_metadata(metadata: Any) -> dict[str, Any]:
    """Copy plain JSON values, rejecting cycles, excessive depth and nonfinite data."""

    def copy(value: Any, active: set[int], depth: int) -> Any:
        if depth > 100:
            raise ValueError("delivery metadata is too deeply nested")
        if value is None or type(value) in (bool, int, str):
            if type(value) is str:
                value.encode("utf-8")
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise ValueError("delivery metadata requires finite numbers")
            return value
        if type(value) not in (dict, list):
            raise TypeError("delivery metadata requires plain JSON values")
        if id(value) in active:
            raise ValueError("delivery metadata contains a cycle")
        active.add(id(value))
        try:
            if type(value) is list:
                return [copy(item, active, depth + 1) for item in value]
            if any(type(key) is not str for key in value):
                raise TypeError("delivery metadata requires string keys")
            for key in value:
                key.encode("utf-8")
            return {key: copy(item, active, depth + 1) for key, item in value.items()}
        finally:
            active.remove(id(value))

    if type(metadata) is not dict:
        raise TypeError("delivery metadata must be a plain dictionary")
    # `copy` of an exact-dict input always takes the dict branch, so the
    # result is a dict; the cast only tells mypy what the guard proves.
    return cast("dict[str, Any]", copy(metadata, set(), 0))


def snapshot_message(message: DeliveryMessage) -> DeliveryMessage:
    """Capture all delivery fields and recursively detach JSON metadata."""
    if any(
        type(value) is not str
        for value in (message.channel, message.recipient, message.subject, message.body)
    ) or (
        message.idempotency_key is not None and type(message.idempotency_key) is not str
    ):
        raise TypeError("delivery fields must be plain strings")
    return DeliveryMessage(
        channel=message.channel,
        recipient=message.recipient,
        subject=message.subject,
        body=message.body,
        metadata=snapshot_metadata(message.metadata),
        idempotency_key=message.idempotency_key,
    )
