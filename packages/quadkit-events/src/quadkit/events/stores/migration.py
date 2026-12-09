"""Event store backend migration utilities (MF-06).

Copies visible events in observed order to a fresh destination and compares
visible event representations. This is not a transactional snapshot or a
proof of complete durable history; backends and writers must be coordinated.

Example::

    from quadkit.events.stores.migration import migrate_store, MigrationResult
    from quadkit.events.stores.memory import InMemoryEventStore
    from quadkit.logging import get_logger

    logger = get_logger(__name__)

    source = InMemoryEventStore()
    target = InMemoryEventStore()

    result = await migrate_store(source, target, batch_size=100)
    logger.info("events_migrated", events_count=result.events_migrated,
                streams_count=result.streams_migrated)
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
import math
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from quadkit.logging import get_logger
from quadkit.primitives import clock as ambient_clock

if TYPE_CHECKING:
    from quadkit.events.stores.base import EventStoreProtocol

logger = get_logger(__name__)


@dataclass
class MigrationResult:
    """Result of a store migration operation."""

    events_migrated: int = 0
    streams_migrated: int = 0
    errors: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=ambient_clock.now)
    completed_at: datetime | None = None

    @property
    def duration_seconds(self) -> float | None:
        """Wall-clock time for the migration in seconds."""
        if self.completed_at is None:
            return None
        return (self.completed_at - self.started_at).total_seconds()

    @property
    def success(self) -> bool:
        """True if migration completed without errors."""
        return len(self.errors) == 0


async def migrate_store(
    source: EventStoreProtocol,
    target: EventStoreProtocol,
    batch_size: int = 100,
    dry_run: bool = False,
) -> MigrationResult:
    """Migrate all events from one EventStoreProtocol to another.

    Reads events from ``source`` in global order using ``stream_all()``,
    then appends them one at a time in that order to a fresh target,
    checking each stream version. This is not a transaction or a snapshot.

    Args:
        source: Source event store to read from.
        target: Target event store to write to.
        batch_size: Requested page size for the source iterator.
        dry_run: If True, read from source but do NOT write to target.

    Returns:
        MigrationResult with counts and any errors encountered.
    """
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean")
    if source is target:
        raise ValueError("source and target must be different stores")
    if any(
        getattr(store, "sequence_cursor_commit_ordered", None) is False
        for store in (source, target)
    ):
        raise ValueError("Known unsafe global event cursor cannot be migrated")

    result = MigrationResult()
    versions: dict[str, int] = {}
    position = 0
    logger.info("Starting event store migration (dry_run=%s)", dry_run)
    try:
        # A fresh destination is required; an existing unrelated stream also
        # invalidates claims about copied global order.
        if not dry_run:
            async for _ in cast("Any", target).stream_all(
                from_position=0, batch_size=1
            ):
                raise ValueError("Target is not empty")

        async for event in cast("Any", source).stream_all(
            from_position=0, batch_size=batch_size
        ):
            raw_stream = getattr(event, "stream_id", None) or getattr(
                event, "aggregate_id", None
            )
            if not isinstance(raw_stream, (str, UUID)) or not str(raw_stream):
                raise ValueError("Source event lacks a stream identifier")
            stream_id = str(raw_stream)
            sequence = getattr(event, "sequence_number", None)
            if type(sequence) is not int or sequence <= position:
                raise ValueError("Source event cursor is missing or non-advancing")
            version = getattr(event, "version", None)
            previous = versions.get(stream_id, 0)
            if type(version) is not int or version != previous + 1:
                raise ValueError("Source stream version is missing or noncontiguous")
            if not dry_run:
                acknowledged = await target.append(
                    stream_id, [event], expected_version=previous
                )
                if type(acknowledged) is not int or acknowledged != version:
                    raise ValueError("Target append acknowledgement is invalid")
            versions[stream_id] = version
            position = sequence
            result.events_migrated += 1
            result.streams_migrated = len(versions)
    except Exception as exc:  # noqa: BLE001 — migration is fail-closed and may be partially written
        logger.error("Event migration aborted", error_type=type(exc).__name__)
        result.errors.append("Migration aborted; target may be partially written")

    result.completed_at = ambient_clock.now()
    logger.info(
        "Migration complete: %d events, %d streams, %d errors (%.2fs)",
        result.events_migrated,
        result.streams_migrated,
        len(result.errors),
        result.duration_seconds or 0,
    )
    return result


def _comparable(value: Any, depth: int = 0) -> Any:
    """Build a strict, type-sensitive representation or fail closed."""
    if depth > 64:
        raise ValueError("Event value nesting exceeds verification limit")
    kind = type(value)
    if value is None or kind in (str, bool, int, bytes):
        return (kind.__name__, value)
    if kind is float:
        if not math.isfinite(value):
            raise ValueError("Non-finite event value")
        return ("float", value.hex())
    if kind in (UUID, datetime):
        return (kind.__name__, str(value))
    if kind in (list, tuple):
        return (kind.__name__, tuple(_comparable(v, depth + 1) for v in value))
    if kind is dict:
        if any(type(k) is not str for k in value):
            raise ValueError("Unsupported event mapping key")
        return (
            "dict",
            tuple((k, _comparable(value[k], depth + 1)) for k in sorted(value)),
        )
    if is_dataclass(value) and not isinstance(value, type):
        attrs = {f.name: getattr(value, f.name) for f in fields(value)}
        attrs.update(getattr(value, "__dict__", {}))
        return (
            "dataclass",
            kind.__module__,
            kind.__qualname__,
            _comparable(attrs, depth + 1),
        )
    raise ValueError("Unsupported event value")


async def verify_migration(
    source: EventStoreProtocol,
    target: EventStoreProtocol,
) -> tuple[bool, list[str]]:
    """Compare visible event values and order, failing closed for unsupported values.

    This compares what each iterator yields, not a consistent snapshot or the
    underlying durable history. Backends may omit, upcast or alter events.
    """
    if any(
        getattr(store, "sequence_cursor_commit_ordered", None) is False
        for store in (source, target)
    ):
        return False, ["Known unsafe global event cursor cannot be verified"]
    sentinel = object()
    source_iter = cast("Any", source).stream_all().__aiter__()
    target_iter = cast("Any", target).stream_all().__aiter__()
    try:
        index = 0
        while True:
            left = await anext(source_iter, sentinel)
            right = await anext(target_iter, sentinel)
            if left is sentinel and right is sentinel:
                return True, []
            index += 1
            if left is sentinel or right is sentinel:
                return False, ["Event count mismatch"]
            try:
                if _comparable(left) != _comparable(right):
                    return False, [f"Event mismatch at ordinal {index}"]
            except Exception:  # noqa: BLE001 — unsupported custom values must not verify
                return False, [f"Event at ordinal {index} cannot be verified"]
    finally:
        for iterator in (source_iter, target_iter):
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()


__all__ = ["MigrationResult", "migrate_store", "verify_migration"]
