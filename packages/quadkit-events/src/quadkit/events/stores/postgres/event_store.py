"""PostgreSQL event store implementation."""

from __future__ import annotations

import contextlib
from copy import copy
from datetime import datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.contracts.data.identifiers import Table
from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.events.exceptions import ConcurrencyError, EventStoreError
from quadkit.events.stores._write_ack import require_single_insert
from quadkit.events.stores.base import AbstractEventStore, StoredEvent
from quadkit.events.stores.postgres.queries import PostgresQueries
from quadkit.logging import get_logger
from quadkit.serialization import dumps, loads

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from quadkit.contracts.data.sql.database import DatabaseProviderProtocol
    from quadkit.events.messages.event import Event
    from quadkit.events.stores.postgres.config import PostgresEventStoreConfig

logger = get_logger(__name__)


def _query_rows(result: Any, message: str) -> list[dict[str, Any]]:
    """Reject failed or malformed pages before consuming their rows."""
    if (
        not isinstance(result, QueryResult)
        or result.success is not True
        or not isinstance(result.rows, list)
        or type(result.row_count) is not int
        or result.row_count != len(result.rows)
        or any(not isinstance(row, dict) for row in result.rows)
    ):
        raise EventStoreError(message)
    return result.rows


def _stream_positions(rows: list[dict[str, Any]], position: int) -> list[int]:
    """Validate all positions before any event on the page is exposed."""
    positions = []
    for row in rows:
        sequence = row.get("global_sequence")
        if type(sequence) is not int or sequence <= position:
            raise EventStoreError("Malformed PostgreSQL event stream page")
        positions.append(sequence)
        position = sequence
    return positions


def _deleted_count(result: Any, message: str) -> int:
    """Require a successful deletion with a nonnegative integer count."""
    if (
        not isinstance(result, DeleteResult)
        or result.success is not True
        or type(result.affected_rows) is not int
        or result.affected_rows < 0
    ):
        raise EventStoreError(message)
    return result.affected_rows


def _event_count(result: Any) -> int:
    rows = _query_rows(result, "Could not count PostgreSQL events")
    if len(rows) != 1 or type(rows[0].get("count")) is not int or rows[0]["count"] < 0:
        raise EventStoreError("Could not count PostgreSQL events")
    return int(rows[0]["count"])


class PostgresEventStore(AbstractEventStore):
    """PostgreSQL event store implementation.

    This store uses the generic DatabaseProviderProtocol for async database access.
    Events are stored with optimistic concurrency control.
    """

    # BIGSERIAL is allocated before commit, so cursors can skip late commits.
    # EventSubscriber uses this marker to refuse unsafe consumption by default;
    # it is not a general capability or a guarantee about other stores.
    sequence_cursor_commit_ordered = False

    def __init__(
        self,
        config: PostgresEventStoreConfig,
        provider: DatabaseProviderProtocol,
        event_serializer: Any | None = None,
    ) -> None:
        """Initialize PostgreSQL event store.

        Args:
            config: PostgreSQL configuration (for table names).
            provider: The generic database provider injected via DI.
            event_serializer: Optional custom event serializer.
        """
        super().__init__()
        self.config = config
        self.provider = provider
        self.event_serializer = event_serializer
        table = Table(self.config.events_table)
        self._table = str(table)
        self._table_name = table.name
        self._connected: bool = False

    async def connect(self) -> None:
        """Connection is managed by the provider."""
        self._connected = True
        logger.info("PostgreSQL event store connected via provider")

    async def append(
        self,
        stream_id: str,
        events: list[Event],
        expected_version: int | None = None,
    ) -> int:
        """Append events to a stream with optimistic concurrency."""
        if not events:
            return await self.get_stream_version(stream_id)

        async with self.provider.transaction():
            # Serialize concurrent appends to the same stream. Under the
            # default READ COMMITTED isolation the version check in
            # ``_write_events`` is check-then-insert: two transactions
            # could both observe the same version and both pass the
            # optimistic check, double-appending events. The per-stream
            # advisory lock (held until transaction end) serializes writers
            # that use this same lock key; other writers can bypass it.
            await self._lock_stream(stream_id)
            return await self._write_events(stream_id, events, expected_version)

    async def _lock_stream(self, stream_id: str) -> None:
        """Require the single void result from the transaction-scoped lock call."""
        result = await self.provider.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0)) AS locked",
            [stream_id],
        )
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or type(result.row_count) is not int
            or result.row_count != 1
            or not isinstance(result.rows, list)
            or len(result.rows) != 1
            or not isinstance(result.rows[0], dict)
            or "locked" not in result.rows[0]
            or result.rows[0]["locked"] is not None
        ):
            raise EventStoreError("Could not lock event stream")

    async def _write_events(
        self,
        stream_id: str,
        events: list[Event],
        expected_version: int | None = None,
    ) -> int:
        """Write events using the currently active provider transaction.

        Must be called within an active ``provider.transaction()`` context.
        Does not manage its own transaction boundary — the caller is responsible
        for wrapping this in a transaction for atomicity.

        Args:
            stream_id: Target event stream identifier.
            events: Events to append.
            expected_version: Optimistic concurrency version check.

        Returns:
            New stream version after appending.
        """
        current_version = await self.get_stream_version(stream_id)

        if expected_version is not None and current_version != expected_version:
            raise ConcurrencyError(stream_id, expected_version, current_version or 0)

        for i, event in enumerate(events):
            version = current_version + i + 1
            event_data = self._serialize_event(event)
            event_id = getattr(event, "id", None) or getattr(event, "event_id", None)

            result = await self.provider.execute(
                PostgresQueries.INSERT_EVENT.format(table=self._table),
                [
                    stream_id,
                    version,
                    str(event_id) if event_id else None,
                    type(event).__name__,
                    dumps(event_data),
                    dumps(getattr(event, "metadata", {})),
                    getattr(event, "timestamp", None),
                ],
            )

            require_single_insert(result, "Could not write event")

        return current_version + len(events)

    async def read(
        self,
        stream_id: str,
        from_version: int = 0,
        to_version: int | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """Read events from a stream (M-15)."""

        query = PostgresQueries.READ_STREAM.format(table=self._table)
        args: list[Any] = [stream_id, from_version, to_version]

        if limit is not None:
            query += " LIMIT $4"
            args.append(limit)

        result = await self.provider.execute_query(query, args)
        rows = _query_rows(result, "Could not read PostgreSQL event stream")
        events = list(map(self._deserialize_event, rows))

        # M-03: Apply upcasting
        return await self._apply_upcasting(events)

    async def get_stream_ids(self) -> list[str]:
        """Get all stream IDs in the store."""
        result = await self.provider.execute_query(
            f"SELECT DISTINCT stream_id FROM {self._table}"  # noqa: S608 — table name from validated Table() identifier, never user input
        )
        rows = _query_rows(result, "Could not read PostgreSQL stream IDs")
        if any(not isinstance(row.get("stream_id"), str) for row in rows):
            raise EventStoreError("Could not read PostgreSQL stream IDs")
        return [row["stream_id"] for row in rows]

    async def compact(self, stream_id: str, up_to_version: int) -> int:
        """Purge retained events; this does not preserve a version high-water mark."""
        if type(up_to_version) is not int or up_to_version < 0:
            raise ValueError("up_to_version must be a non-negative integer")
        async with self.provider.transaction():
            await self._lock_stream(stream_id)
            count_result = await self.provider.execute_query(
                f"SELECT COUNT(*) AS count FROM {self._table} "  # noqa: S608 — table validated at initialization
                "WHERE stream_id = $1 AND stream_version <= $2",
                [stream_id, up_to_version],
            )
            expected = _event_count(count_result)
            result = await self.provider.execute_delete(
                self._table_name,
                "stream_id = $1 AND stream_version <= $2",
                [stream_id, up_to_version],
            )
            count = _deleted_count(result, "Could not compact PostgreSQL event stream")
            if count != expected:
                raise EventStoreError("Could not compact PostgreSQL event stream")
            return count

    async def get_stream_version(self, stream_id: str) -> int:
        """Get the highest retained version, rejecting failed or malformed reads."""
        result = await self.provider.execute_query(
            PostgresQueries.GET_STREAM_VERSION.format(table=self._table),
            [stream_id],
        )
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or type(result.row_count) is not int
            or result.row_count != 1
            or not isinstance(result.rows, list)
            or len(result.rows) != 1
            or not isinstance(result.rows[0], dict)
            or type(result.rows[0].get("version")) is not int
            or result.rows[0]["version"] < 0
        ):
            raise EventStoreError("Could not read event stream version")
        return int(result.rows[0]["version"])

    async def stream_all(
        self,
        from_position: int = 0,
        batch_size: int = 100,
        partition: int | None = None,
        total_partitions: int | None = None,
    ) -> AsyncIterator[Event]:
        """Stream ordered pages; an error may follow earlier yielded events.

        PostgreSQL sequences are allocated before commit, so a later-visible
        row can advance the cursor past an earlier transaction that commits
        afterwards. This cursor alone is not a reliable delivery checkpoint.
        """
        if type(from_position) is not int:
            raise ValueError("from_position must be an integer")
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        if partition is not None or total_partitions is not None:
            if (
                type(partition) is not int
                or type(total_partitions) is not int
                or total_partitions < 1
                or not 0 <= partition < total_partitions
            ):
                raise ValueError("invalid stream partition")
        position = from_position

        while True:
            if partition is not None and total_partitions is not None:
                result = await self.provider.execute_query(
                    PostgresQueries.STREAM_ALL_PARTITIONED.format(table=self._table),
                    [position, batch_size, total_partitions, partition],
                )
            else:
                result = await self.provider.execute_query(
                    PostgresQueries.STREAM_ALL.format(table=self._table),
                    [position, batch_size],
                )

            rows = _query_rows(result, "Could not stream PostgreSQL events")
            if len(rows) > batch_size:
                raise EventStoreError("Malformed PostgreSQL event stream page")
            positions = _stream_positions(rows, position)
            if not rows:
                break

            for row, position in zip(rows, positions, strict=True):
                yield await self._stream_event(row, position)

    async def _stream_event(self, row: dict[str, Any], position: int) -> Event:
        """Copy and stamp the database cursor after deserialization and upcasting."""
        event = self._deserialize_event(row)
        migrated = (await self._apply_upcasting([event]))[0]
        try:
            stamped = copy(migrated)
            if stamped is migrated:
                raise TypeError("event copy is not independent")
            object.__setattr__(stamped, "sequence_number", position)
            if (
                type(stamped.sequence_number) is not int
                or stamped.sequence_number != position
            ):
                raise TypeError("event did not retain stream position")
        except Exception:  # noqa: BLE001 — incompatible custom event cannot carry a cursor
            raise EventStoreError(
                "Could not attach PostgreSQL event stream position"
            ) from None
        return stamped

    async def get_stored_events_since(
        self,
        global_sequence: int = 0,
        *,
        limit: int = 1000,
    ) -> list[StoredEvent]:
        """Get stored events since a global sequence."""
        result = await self.provider.execute_query(
            PostgresQueries.GET_STORED_SINCE.format(table=self._table),
            [global_sequence, limit],
        )

        return [
            StoredEvent(
                global_sequence=int(row["global_sequence"]),
                stream_id=str(row["stream_id"]),
                stream_version=int(row["stream_version"]),
                event_id=row["event_id"],
                event_type=str(row["event_type"]),
                event_data=loads(row["event_data"]),
                metadata=loads(row["metadata"]) if row["metadata"] else {},
                timestamp=row["timestamp"],
            )
            for row in _query_rows(result, "Could not read stored PostgreSQL events")
        ]

    async def stream_by_type(
        self,
        event_types: list[str],
        from_position: int = 0,
    ) -> AsyncIterator[Event]:
        """Stream filtered events after a global position, without a page bound.

        Sequence allocation is not commit order; a cursor can skip late commits.
        """
        if type(from_position) is not int:
            raise ValueError("from_position must be an integer")
        result = await self.provider.execute_query(
            PostgresQueries.STREAM_BY_TYPE.format(table=self._table),
            [from_position, event_types],
        )
        rows = _query_rows(result, "Could not stream PostgreSQL events by type")
        positions = _stream_positions(rows, from_position)
        for row, position in zip(rows, positions, strict=True):
            yield await self._stream_event(row, position)

    async def find_by_type(
        self,
        event_type: str,
        count: int = 100,
        start: int = 0,
    ) -> list[Event]:
        """Get events of a specific type (paged)."""
        result = await self.provider.execute_query(
            PostgresQueries.GET_BY_TYPE_PAGED.format(table=self._table),
            [event_type, count, start],
        )

        rows = _query_rows(result, "Could not find PostgreSQL events by type")
        return list(map(self._deserialize_event, rows))

    async def get_events_count(self, stream_id: str | None = None) -> int:
        """Get total event count."""
        if stream_id is not None:
            result = await self.provider.execute_query(
                f"SELECT COUNT(*) as count FROM {self._table} WHERE stream_id = $1",  # noqa: S608 — table name from validated Table() identifier, never user input
                [stream_id],
            )
        else:
            result = await self.provider.execute_query(
                f"SELECT COUNT(*) as count FROM {self._table}"  # noqa: S608 — table name from validated Table() identifier, never user input
            )

        return _event_count(result)

    async def delete_stream(self, stream_id: str) -> int:
        """Delete retained events, serialized with compatible stream writers."""
        async with self.provider.transaction():
            await self._lock_stream(stream_id)
            expected = await self.get_events_count(stream_id)
            result = await self.provider.execute_delete(
                self._table_name, "stream_id = $1", [stream_id]
            )
            count = _deleted_count(result, "Could not delete PostgreSQL event stream")
            if count != expected:
                raise EventStoreError("Could not delete PostgreSQL event stream")
            return count

    def _serialize_event(self, event: Event) -> dict[str, Any]:
        """Serialize an event to dict."""
        if self.event_serializer:
            return cast("dict[str, Any]", self.event_serializer.serialize(event))
        if hasattr(event, "model_dump"):
            return cast("dict[str, Any]", event.model_dump(mode="json"))
        return dict(getattr(event, "__dict__", {}))

    def _deserialize_event(self, row: Any) -> Event:
        """Deserialize an event from database row."""
        if self.event_serializer:
            from quadkit.events.messages.event import Event as _EventType

            return cast(
                "_EventType",
                self.event_serializer.deserialize(row["event_type"], row["event_data"]),
            )

        event_data = loads(row["event_data"])
        event_id = row.get("event_id")
        try:
            if isinstance(event_id, str):
                event_id = UUID(event_id)
        except (ValueError, TypeError):
            pass

        timestamp = row.get("timestamp")
        if isinstance(timestamp, str):
            with contextlib.suppress(ValueError, TypeError):
                timestamp = datetime.fromisoformat(timestamp)

        occurred_at = event_data.get("occurred_at", timestamp)
        data = {
            **event_data,
            "id": event_id,
            "timestamp": timestamp,
            "occurred_at": occurred_at,
            "version": row.get("stream_version", 0),
            "aggregate_id": row.get("stream_id"),
        }
        from quadkit.events.messages.event import Event as _EventType

        return _EventType(**data)

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check health of the event store."""
        try:
            is_conn = await self.provider.is_connected()
            if not is_conn:
                return HealthCheckResult(
                    status=HealthStatus.UNHEALTHY,
                    error="Provider not connected",
                    component=self.__class__.__name__,
                )

            probe = await self.provider.execute_query("SELECT 1 AS ok")
            probe_rows = _query_rows(probe, "Could not probe PostgreSQL event store")
            if (
                len(probe_rows) != 1
                or type(probe_rows[0].get("ok")) is not int
                or probe_rows[0]["ok"] != 1
            ):
                raise EventStoreError("Could not probe PostgreSQL event store")
            count = await self.get_events_count()
            return HealthCheckResult(
                status=HealthStatus.HEALTHY,
                component=self.__class__.__name__,
                details={
                    "provider": "quadkit-sql",
                    "connected": True,
                    "event_count": count,
                },
            )
        except (
            EventStoreError,
            RuntimeError,
            OSError,
            ConnectionError,
            LookupError,
            AttributeError,
        ) as e:
            return HealthCheckResult(
                status=HealthStatus.UNHEALTHY,
                component=self.__class__.__name__,
                error=type(e).__name__,
                details={"provider": "quadkit-sql"},
            )

    async def close(self) -> None:
        """Cleanup connection resources."""
        self._connected = False

    async def __aenter__(self) -> PostgresEventStore:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.close()
