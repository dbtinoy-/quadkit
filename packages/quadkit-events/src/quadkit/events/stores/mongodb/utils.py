"""Utility functions for MongoDB event store operations."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import datetime
import math
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from quadkit.events.exceptions import EventStoreError

if TYPE_CHECKING:
    from quadkit.events.messages.event import Event


def _document_value(value: Any, depth: int, seen: set[int]) -> Any:
    """Normalize supported values without silently stringifying unknown types."""
    if depth > 64:
        raise ValueError("event payload too deeply nested")
    if value is None or type(value) in (str, bool):
        return value
    if type(value) is int:
        if not -(2**63) <= value < 2**63:
            raise ValueError("integer out of BSON range")
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite number")
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if type(value) in (dict, list):
        identity = id(value)
        if identity in seen:
            raise ValueError("cyclic event payload")
        seen.add(identity)
        try:
            if type(value) is list:
                return [_document_value(item, depth + 1, seen) for item in value]
            if any(type(key) is not str or "\x00" in key for key in value):
                raise ValueError("invalid document key")
            return {
                key: _document_value(item, depth + 1, seen)
                for key, item in value.items()
            }
        finally:
            seen.remove(identity)
    raise TypeError("unsupported event value")


def serialize_event(event: Event, serializer: Any | None = None) -> dict[str, Any]:
    """Serialize supported default values for the document store.

    Custom serializers continue to own their representation.
    """
    if serializer:
        return cast("dict[str, Any]", serializer.serialize(event))
    try:
        if hasattr(event, "model_dump"):
            data = event.model_dump(mode="json")
        else:
            data = dict(getattr(event, "__dict__", {}))
            if is_dataclass(event) and not isinstance(event, type):
                for event_field in fields(event):
                    data[event_field.name] = getattr(event, event_field.name)
        result = _document_value(data, 0, set())
        if not isinstance(result, dict):
            raise TypeError("invalid event payload")
        return result
    except Exception:  # noqa: BLE001 — event payload can contain private values
        raise EventStoreError("Could not encode MongoDB event payload") from None


def deserialize_event(doc: dict[str, Any], serializer: Any | None = None) -> Event:
    """Restore a generic event and its canonical base identity/time fields."""
    if serializer:
        return cast(
            "Event", serializer.deserialize(doc["event_type"], doc["event_data"])
        )

    from quadkit.events.messages.event import Event

    try:
        if not isinstance(doc.get("event_data"), dict):
            raise TypeError("invalid event payload")
        data = dict(doc["event_data"])
        row_id = doc.get("event_id")
        if not isinstance(row_id, (str, UUID)):
            raise TypeError("invalid event id")
        event_id = UUID(str(row_id))
        payload_id = data.get("event_id", event_id)
        if not isinstance(payload_id, (str, UUID)) or UUID(str(payload_id)) != event_id:
            raise ValueError("event identity mismatch")
        data["event_id"] = event_id
        for name in ("aggregate_id", "causation_id", "correlation_id"):
            if isinstance(data.get(name), str):
                data[name] = UUID(data[name])
        if isinstance(data.get("occurred_at"), str):
            data["occurred_at"] = datetime.fromisoformat(data["occurred_at"])
        return Event(**data)
    except Exception:  # noqa: BLE001 — malformed stored data may be sensitive
        raise EventStoreError("Could not restore MongoDB event payload") from None
