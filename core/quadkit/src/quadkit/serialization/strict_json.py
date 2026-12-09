"""Strict, detached JSON values for durable application records.

Unlike the general-purpose serializer, unsupported values are not coerced.
"""

from __future__ import annotations

import json  # noqa: TID251 — durable format must not depend on the configured backend
import math
from typing import Any

__all__ = ["snapshot_json", "strict_json_dumps", "strict_json_loads"]


def snapshot_json(value: Any) -> Any:
    """Detach plain JSON values; reject cycles, surrogates and nonfinite numbers."""

    def copy(item: Any, active: set[int], depth: int) -> Any:
        if depth > 64:
            raise ValueError("JSON value is nested too deeply")
        if item is None or type(item) in (bool, int):
            return item
        if type(item) is str:
            item.encode("utf-8")
            return item
        if type(item) is float:
            if not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            return item
        if type(item) not in (dict, list):
            raise TypeError("JSON value must use plain JSON types")
        identity = id(item)
        if identity in active:
            raise ValueError("JSON value contains a cycle")
        active.add(identity)
        try:
            if type(item) is list:
                return [copy(child, active, depth + 1) for child in item]
            if any(type(key) is not str for key in item):
                raise TypeError("JSON object keys must be strings")
            for key in item:
                key.encode("utf-8")
            return {key: copy(child, active, depth + 1) for key, child in item.items()}
        finally:
            active.remove(identity)

    return copy(value, set(), 0)


def strict_json_dumps(value: Any) -> str:
    """Serialize a snapshot, without backend-specific conversions."""
    return json.dumps(
        snapshot_json(value), allow_nan=False, ensure_ascii=True, separators=(",", ":")
    )


def strict_json_loads(value: str) -> Any:
    """Parse strict JSON with unique object keys and finite values."""
    if type(value) is not str:
        raise TypeError("JSON input must be text")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in items:
            if key in result:
                raise ValueError("Duplicate JSON object key")
            result[key] = item
        return result

    def constant(_value: str) -> Any:
        raise ValueError("Nonfinite JSON number")

    return snapshot_json(
        json.loads(value, object_pairs_hook=pairs, parse_constant=constant)
    )
