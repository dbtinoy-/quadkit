"""Opt-in append-only single-key Redis snapshot feed.

This is not a durable checkpoint or a failover protocol. See the guide for
required primary, persistence, retention, fencing and migration controls.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.redis_atomic import (
    _FORMAT,
    AtomicRedisEventStore,
    _decode_event,
    _integer,
    _stream_id,
    _validate_document,
)
from quadkit.serialization.strict_json import strict_json_loads

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from quadkit.events.messages.event import Event

__all__ = ["RedisRetainedFeed", "RedisRetainedPage"]

_FORMAT_RETAINED = "quadkit.retained-redis-events.v1"
_MAX_PAGE = 10_000


@dataclass(frozen=True)
class RedisRetainedPage:
    """A page from one atomic document read, with the snapshot high-water mark."""

    feed_id: UUID
    after_position: int
    highwater: int
    events: tuple[Event, ...]


class RedisRetainedFeed(AtomicRedisEventStore):
    """Explicitly initialized append-only feed on one isolated atomic key.

    The inherited generic subscriber guard intentionally stays enabled; this
    class cannot verify deployment durability, routing or external checkpoints.
    """

    sequence_cursor_commit_ordered = False
    _document_format = _FORMAT_RETAINED
    _backend_name = "Redis"

    def __init__(
        self,
        store: Any,
        namespace: str,
        feed_id: UUID,
        *,
        max_state_bytes: int = 4_194_304,
        max_attempts: int = 64,
    ) -> None:
        if type(feed_id) is not UUID or feed_id.int == 0:
            raise ValueError("feed_id must be a nonzero UUID")
        super().__init__(
            store, namespace, max_state_bytes=max_state_bytes, max_attempts=max_attempts
        )
        self._key = f"{namespace}:retained-events-v1"
        self._feed_id = feed_id

    @property
    def feed_id(self) -> UUID:
        """The expected operator-assigned feed incarnation."""
        return self._feed_id

    async def initialize(self) -> None:
        """Create an empty feed once; never recreate it implicitly after loss."""
        if not await self._write(
            None, {"format": _FORMAT, "sequence": 0, "streams": {}}
        ):
            raise EventStoreError(f"Retained {self._backend_name} feed already exists")

    async def _read(self) -> tuple[str, dict[str, Any]]:
        try:
            raw = await self._store.get(self._key)
        except Exception:  # noqa: BLE001 — backend messages may contain sensitive data
            raise EventStoreError(
                f"Retained {self._backend_name} feed read failed"
            ) from None
        if raw is None:
            raise EventStoreError(
                f"Retained {self._backend_name} feed is missing; reconciliation required"
            )
        try:
            if type(raw) is not str or len(raw.encode("utf-8")) > self._max_state_bytes:
                raise ValueError("Invalid document")
            document = strict_json_loads(raw)
            if (
                type(document) is not dict
                or set(document) != {"format", "feed_id", "sequence", "streams"}
                or document["format"] != self._document_format
                or type(document["feed_id"]) is not str
                or document["feed_id"] != str(self._feed_id)
            ):
                raise ValueError("Invalid feed identity")
            parsed = _validate_document(
                {
                    "format": _FORMAT,
                    "sequence": document["sequence"],
                    "streams": document["streams"],
                }
            )
            # AtomicRedisEventStore allows compaction. This feed does not: every
            # stream must start at version 1 and every global position survives.
            if any(
                len(stream["events"]) != stream["version"]
                or not stream["events"]
                or stream["events"][0]["version"] != 1
                for stream in parsed["streams"].values()
            ):
                raise ValueError("History is not fully retained")
            return raw, parsed
        except Exception:  # noqa: BLE001 — stored documents may contain sensitive data
            raise EventStoreError(
                f"Invalid retained {self._backend_name} feed or identity"
            ) from None

    async def _write(self, previous: str | None, document: dict[str, Any]) -> bool:
        stored = {
            "format": self._document_format,
            "feed_id": str(self._feed_id),
            "sequence": document["sequence"],
            "streams": document["streams"],
        }
        return await super()._write(previous, stored)

    async def compact(self, stream_id: str, up_to_version: int) -> int:
        """Retained feeds cannot compact history."""
        _stream_id(stream_id)
        _integer(up_to_version, "up_to_version")
        raise EventStoreError(
            f"Retained {self._backend_name} feed does not support compaction"
        )

    async def read_page(
        self, after_position: int = 0, limit: int = 100
    ) -> RedisRetainedPage:
        """Read an exclusive bounded page from one validated document snapshot."""
        _integer(after_position, "after_position")
        _integer(limit, "limit", minimum=1)
        if limit > _MAX_PAGE:
            raise ValueError("limit must not exceed 10000")
        _, document = await self._read()
        highwater = document["sequence"]
        if after_position > highwater:
            raise EventStoreError(
                f"Retained {self._backend_name} checkpoint is ahead of feed"
            )
        records = [
            event
            for stream in document["streams"].values()
            for event in stream["events"]
            if event["sequence_number"] > after_position
        ]
        records.sort(key=lambda event: event["sequence_number"])
        events = tuple(_decode_event(event) for event in records[:limit])
        return RedisRetainedPage(self._feed_id, after_position, highwater, events)

    async def stream_all(
        self,
        from_position: int = 0,
        batch_size: int = 100,
        partition: int | None = None,
        total_partitions: int | None = None,
    ) -> AsyncIterator[Event]:
        """Yield one fully validated snapshot, rejecting an ahead checkpoint."""
        _integer(from_position, "from_position")
        _integer(batch_size, "batch_size", minimum=1)
        if partition is not None or total_partitions is not None:
            raise ValueError(
                f"Partitioned retained {self._backend_name} streaming is unsupported"
            )
        _, document = await self._read()
        if from_position > document["sequence"]:
            raise EventStoreError(
                f"Retained {self._backend_name} checkpoint is ahead of feed"
            )
        records = [
            event
            for stream in document["streams"].values()
            for event in stream["events"]
            if event["sequence_number"] > from_position
        ]
        records.sort(key=lambda event: event["sequence_number"])
        for event in records:
            yield _decode_event(event)
