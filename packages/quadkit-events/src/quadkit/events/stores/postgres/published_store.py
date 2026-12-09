"""Opt-in typed event-store adapter for a PostgreSQL publication feed.

The cursor remains explicitly guarded until deployment and migration guarantees
are enforced. The feed is published separately and is not necessarily current.
"""

from __future__ import annotations

from copy import copy
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.base import AbstractEventStore
from quadkit.events.stores.postgres.event_store import PostgresEventStore
from quadkit.events.stores.postgres.publication import (
    PostgresEventPublication,
    _positive,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from quadkit.events.messages.event import Event
    from quadkit.events.types import StreamInfo

__all__ = ["PostgresPublishedEventStore"]


class PostgresPublishedEventStore(AbstractEventStore):
    """Read typed publication-order pages while delegating stream writes/reads.

    This adapter does not run the publisher or own either connection. Use only
    with the same source database/table and the operational controls in GUIDE.md.
    """

    # The publication algorithm addresses source commit inversions, but storage
    # identity, retention, failover and migration are not enforced here.
    sequence_cursor_commit_ordered = False

    def __init__(
        self, source: PostgresEventStore, publication: PostgresEventPublication
    ) -> None:
        super().__init__()
        if not isinstance(source, PostgresEventStore) or not isinstance(
            publication, PostgresEventPublication
        ):
            raise TypeError("A PostgreSQL event store and publication are required")
        if source._table != publication._events:
            raise ValueError("Publication must reference the source event table")
        self._source = source
        self._publication = publication

    async def append(
        self, stream_id: str, events: list[Event], expected_version: int | None = None
    ) -> int:
        """Append to the source; publishing is a separate operation."""
        return await self._source.append(stream_id, events, expected_version)

    async def read(
        self,
        stream_id: str,
        from_version: int = 0,
        to_version: int | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """Read the source stream, including rows not yet published."""
        return await self._source.read(stream_id, from_version, to_version, limit)

    async def get_stream_version(self, stream_id: str) -> int:
        """Read the source stream version, not a feed position."""
        return await self._source.get_stream_version(stream_id)

    async def stream_exists(self, stream_id: str) -> bool:
        return await self._source.stream_exists(stream_id)

    async def get_stream_info(self, stream_id: str) -> StreamInfo | None:
        return await self._source.get_stream_info(stream_id)

    async def compact(self, stream_id: str, up_to_version: int) -> int:
        """Prevent this adapter from deleting published or unpublished history."""
        raise EventStoreError("Compaction is unsupported for a publication feed")

    async def _decode_page(
        self, rows: list[dict[str, Any]], position: int, limit: int
    ) -> list[tuple[str, int, Event]]:
        try:
            if type(rows) is not list or len(rows) > limit:
                raise ValueError("Invalid page")
            events = []
            for row in rows:
                if type(row) is not dict:
                    raise ValueError("Invalid row")
                cursor = row.get("publication_position")
                if type(cursor) is not int or cursor != position + 1:
                    raise ValueError("Invalid cursor")
                position = cursor
                if (
                    type(row.get("source_sequence")) is not int
                    or row["source_sequence"] < 1
                    or type(row.get("stream_version")) is not int
                    or row["stream_version"] < 1
                    or type(row.get("stream_id")) is not str
                    or not row["stream_id"]
                    or type(row.get("event_type")) is not str
                    or not row["event_type"]
                    or not isinstance(row.get("event_data"), (str, bytes))
                    or type(row.get("event_id")) is not str
                    or "metadata" not in row
                    or "timestamp" not in row
                ):
                    raise ValueError("Invalid event row")
                # Normalize row-owned metadata before upcasting, then reapply it
                # to an independent copy of the migrated event as well.
                original = self._source._deserialize_event(row)
                if not isinstance(original, DomainEvent):
                    raise TypeError("Invalid decoded event")
                event = copy(original)
                if event is original or not isinstance(event, DomainEvent):
                    raise ValueError("Event must be independently copyable")
                event_id = UUID(row["event_id"])
                # Defensive: a sloppy deserializer may leave an ISO string.
                occurred: Any = event.occurred_at
                if type(occurred) is str:
                    occurred = datetime.fromisoformat(occurred)
                if not isinstance(occurred, datetime) or occurred.utcoffset() is None:
                    raise ValueError("Invalid event timestamp")

                def stamp(target: DomainEvent) -> None:
                    object.__setattr__(target, "event_id", event_id)
                    object.__setattr__(target, "occurred_at", occurred)
                    object.__setattr__(target, "version", row["stream_version"])
                    object.__setattr__(target, "sequence_number", cursor)
                    object.__setattr__(target, "stream_id", row["stream_id"])
                    if (
                        target.event_id != event_id
                        or target.occurred_at != occurred
                        or getattr(target, "version", None) != row["stream_version"]
                        or target.sequence_number != cursor
                        or getattr(target, "stream_id", None) != row["stream_id"]
                    ):
                        raise ValueError("Invalid decoded event metadata")

                stamp(event)
                migrated = await self._source._apply_upcasting([event])
                if type(migrated) is not list or len(migrated) != 1:
                    raise TypeError("Invalid upcast event")
                result = migrated[0]
                if not isinstance(result, DomainEvent):
                    raise TypeError("Invalid upcast event")
                event = copy(result)
                if event is result or not isinstance(event, DomainEvent):
                    raise ValueError("Event must be independently copyable")
                stamp(event)
                events.append((row["event_type"], cursor, event))
            return events
        except Exception:  # noqa: BLE001 — data and serializer errors may contain private values
            raise EventStoreError(
                "Could not decode PostgreSQL publication page"
            ) from None

    async def stream_all(
        self,
        from_position: int = 0,
        batch_size: int = 100,
        partition: int | None = None,
        total_partitions: int | None = None,
    ) -> AsyncIterator[Event]:
        """Yield publication positions exclusively from bounded checked pages."""
        _positive(from_position, "from_position", allow_zero=True)
        _positive(batch_size, "batch_size")
        if partition is not None or total_partitions is not None:
            raise ValueError("Partitioned publication streaming is unsupported")
        position = from_position
        while True:
            rows = await self._publication.read_batch(position, batch_size)
            decoded = await self._decode_page(rows, position, batch_size)
            if not decoded:
                break
            for _, cursor, event in decoded:
                position = cursor
                yield event

    async def stream_by_type(
        self, event_types: list[str], from_position: int = 0
    ) -> AsyncIterator[Event]:
        """Filter by persisted source event type after validating each full page."""
        if type(event_types) is not list or any(
            type(name) is not str or not name for name in event_types
        ):
            raise ValueError("event_types must be a list of nonempty strings")
        _positive(from_position, "from_position", allow_zero=True)
        names = set(event_types)
        position = from_position
        while True:
            rows = await self._publication.read_batch(position, 100)
            decoded = await self._decode_page(rows, position, 100)
            if not decoded:
                break
            for name, cursor, event in decoded:
                position = cursor
                if name in names:
                    yield event

    async def read_all(
        self, position: int = 0, count: int | None = None
    ) -> list[Event]:
        """Read published events with an inclusive position, unlike stream_all."""
        _positive(position, "position", allow_zero=True)
        if count is not None:
            _positive(count, "count")
        result: list[Event] = []
        async for event in self.stream_all(max(0, position - 1), count or 100):
            result.append(event)
            if count is not None and len(result) == count:
                break
        return result

    async def close(self) -> None:
        """The caller owns the source store and publication connection."""
