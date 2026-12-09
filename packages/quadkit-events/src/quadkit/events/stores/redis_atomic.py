"""Bounded single-key CAS event store for an explicitly isolated namespace.

This is separate from the legacy multi-key RedisEventStore. It requires a
linearizable state-store GET, insert-if-absent and string compare-and-set.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from quadkit.events.exceptions import ConcurrencyError, EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.base import AbstractEventStore
from quadkit.serialization.strict_json import (
    snapshot_json,
    strict_json_dumps,
    strict_json_loads,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from quadkit.events.types import StreamInfo

__all__ = ["AtomicRedisEventStore"]

_FORMAT = "quadkit.atomic-redis-events.v1"
_MAX_SEQUENCE = 2**63 - 1


def _stream_id(stream_id: object) -> str:
    if type(stream_id) is not str or not stream_id.strip():
        raise ValueError("stream_id must be a nonempty string")
    stream_id.encode("utf-8")
    return stream_id


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum or value > _MAX_SEQUENCE:
        raise ValueError(f"{name} must be a valid integer")
    return value


def _encode_event(event: Event) -> dict[str, Any]:
    try:
        # Generic events retain their extra attributes. Unknown subclasses need
        # an explicit typed serializer, which this store does not provide.
        if type(event) is not Event:
            raise TypeError("Expected a generic event")
        data = {f.name: getattr(event, f.name) for f in fields(event)}
        data.update(vars(event))
        for key in ("event_id", "aggregate_id", "causation_id", "correlation_id"):
            value = data.get(key)
            if value is None and key != "event_id":
                continue
            if not isinstance(value, UUID):
                raise TypeError("Invalid event UUID")
            data[key] = str(value)
        occurred = data.get("occurred_at")
        if not isinstance(occurred, datetime) or occurred.utcoffset() is None:
            raise ValueError("Invalid event time")
        data["occurred_at"] = occurred.isoformat()
        if type(data.get("event_type")) is not str or not data["event_type"].strip():
            raise ValueError("Invalid event type")
        for key in ("aggregate_type", "actor_id"):
            if data.get(key) is not None and type(data[key]) is not str:
                raise TypeError("Invalid event field")
        _integer(data.get("schema_version"), "schema_version", minimum=1)
        # Storage controls both cursors; do not retain values supplied by callers.
        data["version"] = 0
        data["sequence_number"] = 0
        return cast("dict[str, Any]", snapshot_json(data))
    except Exception:  # noqa: BLE001 — event content and custom hooks may be private
        raise EventStoreError("Could not encode atomic Redis event") from None


def _decode_event(data: dict[str, Any]) -> Event:
    try:
        values = dict(data)
        if not {field.name for field in fields(Event)}.issubset(values):
            raise ValueError("Missing event field")
        for key in ("event_id", "aggregate_id", "causation_id", "correlation_id"):
            value = values.get(key)
            if value is None and key != "event_id":
                continue
            if type(value) is not str:
                raise ValueError("Invalid event UUID")
            values[key] = UUID(value)
        if type(values.get("occurred_at")) is not str:
            raise ValueError("Invalid event time")
        occurred = datetime.fromisoformat(values["occurred_at"])
        if occurred.utcoffset() is None:
            raise ValueError("Invalid event time")
        values["occurred_at"] = occurred
        if (
            type(values.get("event_type")) is not str
            or not values["event_type"].strip()
        ):
            raise ValueError("Invalid event type")
        for key in ("aggregate_type", "actor_id"):
            if values.get(key) is not None and type(values[key]) is not str:
                raise ValueError("Invalid event field")
        _integer(values.get("schema_version"), "schema_version", minimum=1)
        _integer(values.get("version"), "version", minimum=1)
        _integer(values.get("sequence_number"), "sequence_number", minimum=1)
        return Event(**values)
    except Exception:  # noqa: BLE001 — malformed event data may contain secrets
        raise EventStoreError("Invalid atomic Redis event") from None


def _validate_document(doc: Any) -> dict[str, Any]:
    try:
        if type(doc) is not dict or set(doc) != {"format", "sequence", "streams"}:
            raise ValueError("Invalid event document")
        if doc["format"] != _FORMAT or type(doc["streams"]) is not dict:
            raise ValueError("Invalid event document")
        sequence = _integer(doc["sequence"], "sequence")
        positions: set[int] = set()
        version_total = 0
        for stream, value in doc["streams"].items():
            _stream_id(stream)
            if type(value) is not dict or set(value) != {"version", "events"}:
                raise ValueError("Invalid event stream")
            version = _integer(value["version"], "version", minimum=1)
            if version > sequence or type(value["events"]) is not list:
                raise ValueError("Invalid event stream")
            version_total += version
            previous = 0
            last_position = 0
            for raw_event in value["events"]:
                if type(raw_event) is not dict:
                    raise ValueError("Invalid event")
                event = _decode_event(raw_event)
                if previous and event.version != previous + 1:
                    raise ValueError("Invalid stream versions")
                position = event.sequence_number
                if (
                    position is None
                    or position <= last_position
                    or position > sequence
                    or position in positions
                ):
                    raise ValueError("Invalid event positions")
                positions.add(position)
                previous = event.version
                last_position = position
            if previous and previous != version:
                raise ValueError("Invalid stream tail")
        if version_total != sequence:
            raise ValueError("Invalid event sequence")
        return doc
    except Exception:  # noqa: BLE001 — persisted data may contain private values
        raise EventStoreError("Invalid atomic Redis event document") from None


class AtomicRedisEventStore(AbstractEventStore):
    """Atomic single-key per-stream writes, with bounded state and CAS retries.

    Known cursor safety remains unverified across Redis failover, resets and
    non-primary reads, so checkpoint-based consumers still reject this store.
    """

    sequence_cursor_commit_ordered = False

    def __init__(
        self,
        store: Any,
        namespace: str,
        *,
        max_state_bytes: int = 4_194_304,
        max_attempts: int = 64,
    ) -> None:
        """Use a fresh namespace and a conforming atomic string state store."""
        super().__init__()
        if type(namespace) is not str or not namespace.strip():
            raise ValueError("namespace must be a nonempty string")
        namespace.encode("utf-8")
        if (
            type(max_state_bytes) is not int
            or not 1 <= max_state_bytes <= 64 * 1024 * 1024
        ):
            raise ValueError("max_state_bytes must be between 1 and 67108864")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 1000:
            raise ValueError("max_attempts must be between 1 and 1000")
        if any(
            not callable(getattr(store, name, None))
            for name in ("get", "set_if_absent", "compare_and_set")
        ):
            raise TypeError("Atomic state store capabilities are required")
        self._store = store
        self._key = f"{namespace}:atomic-events-v1"
        self._max_state_bytes = max_state_bytes
        self._max_attempts = max_attempts

    async def _read(self) -> tuple[str | None, dict[str, Any]]:
        try:
            raw = await self._store.get(self._key)
        except Exception:  # noqa: BLE001 — backend messages may contain keys and payloads
            raise EventStoreError("Atomic Redis event read failed") from None
        if raw is None:
            return None, {"format": _FORMAT, "sequence": 0, "streams": {}}
        try:
            if type(raw) is not str or len(raw.encode("utf-8")) > self._max_state_bytes:
                raise ValueError("Invalid event document")
            return raw, _validate_document(strict_json_loads(raw))
        except Exception:  # noqa: BLE001 — persisted data may contain private values
            raise EventStoreError("Invalid atomic Redis event document") from None

    async def _write(self, previous: str | None, document: dict[str, Any]) -> bool:
        try:
            encoded = strict_json_dumps(document)
            if len(encoded.encode("utf-8")) > self._max_state_bytes:
                raise EventStoreError("Atomic Redis event document exceeds size limit")
        except EventStoreError:
            raise
        except Exception:  # noqa: BLE001 — data encoding may expose private values
            raise EventStoreError(
                "Could not encode atomic Redis event document"
            ) from None
        try:
            result = (
                await self._store.set_if_absent(self._key, encoded, None)
                if previous is None
                else await self._store.compare_and_set(
                    self._key, previous, encoded, None
                )
            )
        except Exception:  # noqa: BLE001 — a backend failure may follow an effect
            raise EventStoreError(
                "Atomic Redis event write failed; outcome unknown"
            ) from None
        if type(result) is not bool:
            raise EventStoreError(
                "Invalid atomic Redis event acknowledgement; outcome unknown"
            )
        return result

    async def append(
        self, stream_id: str, events: list[Event], expected_version: int | None = None
    ) -> int:
        """CAS-append a batch; failed or cancelled writes can have unknown outcome."""
        stream_id = _stream_id(stream_id)
        if type(events) is not list:
            raise TypeError("events must be a list")
        if expected_version is not None:
            _integer(expected_version, "expected_version")
        encoded_events = [_encode_event(event) for event in events]
        for _ in range(self._max_attempts):
            previous, doc = await self._read()
            stream = doc["streams"].get(stream_id)
            current = stream["version"] if stream else 0
            if expected_version is not None and current != expected_version:
                raise ConcurrencyError(
                    expected_version=expected_version, actual_version=current
                )
            if not encoded_events:
                return current
            if (
                current + len(encoded_events) > _MAX_SEQUENCE
                or doc["sequence"] + len(encoded_events) > _MAX_SEQUENCE
            ):
                raise EventStoreError("Atomic Redis event sequence exhausted")
            if stream is None:
                stream = {"version": 0, "events": []}
                doc["streams"][stream_id] = stream
            for event in encoded_events:
                current += 1
                doc["sequence"] += 1
                stream["events"].append(
                    {**event, "version": current, "sequence_number": doc["sequence"]}
                )
            stream["version"] = current
            if await self._write(previous, doc):
                return current
        raise EventStoreError("Atomic Redis event contention limit exceeded")

    async def read(
        self,
        stream_id: str,
        from_version: int = 0,
        to_version: int | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """Read one immutable document snapshot with inclusive version bounds."""
        stream_id = _stream_id(stream_id)
        _integer(from_version, "from_version")
        if to_version is not None:
            _integer(to_version, "to_version")
            if to_version < from_version:
                raise ValueError("to_version must not precede from_version")
        if limit is not None:
            _integer(limit, "limit", minimum=1)
        _, doc = await self._read()
        entry = doc["streams"].get(stream_id)
        if entry is None:
            return []
        records = [
            raw
            for raw in entry["events"]
            if raw["version"] >= from_version
            and (to_version is None or raw["version"] <= to_version)
        ]
        if limit is not None:
            records = records[:limit]
        return [_decode_event(raw) for raw in records]

    async def load(self, stream_id: str, after_version: int = 0) -> list[Event]:
        """Read events strictly after a stream version."""
        stream_id = _stream_id(stream_id)
        _integer(after_version, "after_version")
        if after_version == _MAX_SEQUENCE:
            await (
                self._read()
            )  # Validate the snapshot even when no later version exists.
            return []
        return await self.read(stream_id, from_version=after_version + 1)

    async def get_stream_version(self, stream_id: str) -> int:
        """Return the logical version even after compaction."""
        stream_id = _stream_id(stream_id)
        _, doc = await self._read()
        stream = doc["streams"].get(stream_id)
        return stream["version"] if stream else 0

    async def stream_exists(self, stream_id: str) -> bool:
        """A fully compacted stream still has a logical version."""
        return await self.get_stream_version(stream_id) > 0

    async def get_stream_info(self, stream_id: str) -> StreamInfo | None:
        """Describe the logical version and currently retained event history."""
        from quadkit.events.types import StreamInfo

        stream_id = _stream_id(stream_id)
        _, doc = await self._read()
        entry = doc["streams"].get(stream_id)
        if entry is None:
            return None
        events = [_decode_event(raw) for raw in entry["events"]]
        return StreamInfo(
            stream_id=stream_id,
            aggregate_type=events[0].aggregate_type if events else None,
            version=entry["version"],
            event_count=len(events),
            created_at=events[0].occurred_at if events else None,
            updated_at=events[-1].occurred_at if events else None,
        )

    async def read_all(
        self, position: int = 0, count: int | None = None
    ) -> list[Event]:
        """Read a snapshot with an inclusive starting position."""
        _integer(position, "position")
        if count is not None:
            _integer(count, "count", minimum=1)
        events: list[Event] = []
        async for event in self.stream_all(max(0, position - 1)):
            events.append(event)
            if count is not None and len(events) >= count:
                break
        return events

    async def compact(self, stream_id: str, up_to_version: int) -> int:
        """CAS-remove a stream prefix without resetting its logical version."""
        stream_id = _stream_id(stream_id)
        _integer(up_to_version, "up_to_version")
        for _ in range(self._max_attempts):
            previous, doc = await self._read()
            stream = doc["streams"].get(stream_id)
            if stream is None:
                return 0
            retained = [
                event for event in stream["events"] if event["version"] > up_to_version
            ]
            deleted = len(stream["events"]) - len(retained)
            if not deleted:
                return 0
            stream["events"] = retained
            if await self._write(previous, doc):
                return deleted
        raise EventStoreError("Atomic Redis event contention limit exceeded")

    async def stream_all(
        self,
        from_position: int = 0,
        batch_size: int = 100,
        partition: int | None = None,
        total_partitions: int | None = None,
    ) -> AsyncIterator[Event]:
        """Yield an in-memory snapshot, not a validated durable checkpoint feed."""
        _integer(from_position, "from_position")
        _integer(batch_size, "batch_size", minimum=1)
        if partition is not None or total_partitions is not None:
            raise ValueError("Partitioned atomic Redis event streaming is unsupported")
        _, doc = await self._read()
        records = [
            event
            for stream in doc["streams"].values()
            for event in stream["events"]
            if event["sequence_number"] > from_position
        ]
        records.sort(key=lambda event: event["sequence_number"])
        for event in records:
            yield _decode_event(event)

    async def stream_by_type(
        self, event_types: list[str], from_position: int = 0
    ) -> AsyncIterator[Event]:
        """Yield matching event types in snapshot position order."""
        if type(event_types) is not list or any(
            type(name) is not str or not name.strip() for name in event_types
        ):
            raise ValueError("event_types must be a list of nonempty strings")
        names = set(event_types)
        async for event in self.stream_all(from_position):
            if event.event_type in names:
                yield event

    async def close(self) -> None:
        """The caller owns the underlying state store lifecycle."""
