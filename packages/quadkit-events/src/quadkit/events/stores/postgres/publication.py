"""Post-commit publication positions for an explicitly provisioned PostgreSQL feed.

This low-level building block does not implement EventStoreProtocol or override
its unsafe-cursor guard. See the guide for required schema and limitations.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from quadkit.contracts.data.identifiers import Table
from quadkit.events.exceptions import EventStoreError

__all__ = ["PostgresEventPublication", "PublicationAudit"]

_MAX_POSITION = 2**63 - 1


def _positive(value: object, name: str, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if type(value) is not int or not minimum <= value <= _MAX_POSITION:
        raise ValueError(f"{name} must be a valid integer")
    return value


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


@dataclass(frozen=True)
class PublicationAudit:
    """One database snapshot, not proof that source history is complete."""

    source_count: int
    published_count: int
    pending_count: int
    last_position: int


class PostgresEventPublication:
    """Serialize publication of committed source rows on a dedicated connection.

    This is a low-level, opt-in primitive, not a subscriber or a migration.
    See the guide for schema, isolation and operational preconditions.
    """

    def __init__(
        self,
        connection: Any,
        *,
        events_table: str,
        feed_table: str,
        counter_table: str,
    ) -> None:
        tables = [Table(name) for name in (events_table, feed_table, counter_table)]
        if len({table.name for table in tables}) != 3:
            raise ValueError("source, feed and counter tables must be distinct")
        self._events, self._feed, self._counter = map(str, tables)
        self._connection = connection
        self._lock = asyncio.Lock()
        self._cancelled = False

    def _check_transaction(self) -> None:
        if self._cancelled:
            raise EventStoreError(
                "Publication connection must be replaced after cancellation"
            )
        try:
            active = self._connection.is_in_transaction()
        except Exception:  # noqa: BLE001 — backend error text may contain private details
            raise EventStoreError("Could not inspect publication connection") from None
        if type(active) is not bool:
            raise EventStoreError("Invalid publication connection state")
        if active:
            raise EventStoreError("Publication requires a dedicated idle connection")

    def _terminate_after_cancellation(self) -> None:
        # Cancellation may interrupt transaction entry or commit before asyncpg
        # can clean up. This connection is exclusively owned by the caller;
        # invalidate it and best-effort terminate to release any database locks.
        self._cancelled = True
        try:
            terminate = getattr(self._connection, "terminate", None)
            if callable(terminate):
                terminate()
        except Exception:  # noqa: BLE001 — never mask cancellation
            pass

    def _check_cancellation_after_error(self) -> None:
        try:
            _raise_if_cancelling()
        except asyncio.CancelledError:
            self._terminate_after_cancellation()
            raise

    async def publish_batch(self, limit: int = 100) -> int:
        """Publish up to limit committed rows atomically; failures can be ambiguous.

        The transaction acquires only the publication counter before examining
        source rows. It never takes a lock used by normal event writers. The
        source row's foreign-key check can still interact with deletions.
        """
        _positive(limit, "limit")
        async with self._lock:
            self._check_transaction()
            try:
                _raise_if_cancelling()
                async with self._connection.transaction(isolation="read_committed"):
                    _raise_if_cancelling()
                    count = await self._publish_in_transaction(limit)
                _raise_if_cancelling()
                return count
            except asyncio.CancelledError:
                self._terminate_after_cancellation()
                raise
            except EventStoreError:
                self._check_cancellation_after_error()
                raise
            except Exception:  # noqa: BLE001 — DB errors may include private event data
                self._check_cancellation_after_error()
                raise EventStoreError(
                    "PostgreSQL publication failed; outcome unknown"
                ) from None

    async def _publish_in_transaction(self, limit: int) -> int:
        """Internal: caller owns connection, validation, transaction and error handling."""
        current = await self._connection.fetchval(
            f"SELECT position FROM {self._counter} WHERE id = 1 FOR UPDATE"  # noqa: S608 — validated table
        )
        _raise_if_cancelling()
        if type(current) is not int or not 0 <= current <= _MAX_POSITION:
            raise EventStoreError("Invalid publication counter")
        # Start this statement only after acquiring the counter lock:
        # under READ COMMITTED it sees the preceding publisher's commit.
        records = await self._connection.fetch(
            f"SELECT e.global_sequence FROM {self._events} AS e "  # noqa: S608 — validated tables
            f"WHERE NOT EXISTS (SELECT 1 FROM {self._feed} AS f "
            "WHERE f.source_sequence = e.global_sequence) "
            "ORDER BY e.global_sequence LIMIT $1",
            limit,
        )
        _raise_if_cancelling()
        source = [record["global_sequence"] for record in records]
        if (
            len(source) > limit
            or any(type(item) is not int or item < 1 for item in source)
            or any(a >= b for a, b in pairwise(source))
            or current + len(source) > _MAX_POSITION
        ):
            raise EventStoreError("Invalid publication source page")
        if source:
            inserted = await self._connection.fetchval(
                f"WITH inserted AS (INSERT INTO {self._feed} "  # noqa: S608 — validated table
                "(position, source_sequence) "
                "SELECT $1::bigint + ordinality, source_sequence "
                "FROM unnest($2::bigint[]) WITH ORDINALITY AS x(source_sequence, ordinality) "
                "RETURNING 1) SELECT count(*) FROM inserted",
                current,
                source,
            )
            _raise_if_cancelling()
            if type(inserted) is not int or inserted != len(source):
                raise EventStoreError("Invalid publication insert acknowledgement")
            updated = await self._connection.fetchval(
                f"UPDATE {self._counter} SET position = $1 "  # noqa: S608 — validated table
                "WHERE id = 1 AND position = $2 RETURNING position",
                current + len(source),
                current,
            )
            _raise_if_cancelling()
            if type(updated) is not int or updated != current + len(source):
                raise EventStoreError("Invalid publication counter acknowledgement")
        return len(source)

    async def read_batch(
        self, after_position: int = 0, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Read a committed page; position is exclusive, not a source sequence."""
        _positive(after_position, "after_position", allow_zero=True)
        _positive(limit, "limit")
        async with self._lock:
            self._check_transaction()
            try:
                _raise_if_cancelling()
                async with self._connection.transaction(
                    isolation="repeatable_read", readonly=True
                ):
                    _raise_if_cancelling()
                    result = await self._read_in_transaction(after_position, limit)
                _raise_if_cancelling()
                return result
            except asyncio.CancelledError:
                self._terminate_after_cancellation()
                raise
            except EventStoreError:
                self._check_cancellation_after_error()
                raise
            except Exception:  # noqa: BLE001 — DB errors may include private event data
                self._check_cancellation_after_error()
                raise EventStoreError("PostgreSQL publication read failed") from None

    async def _read_in_transaction(
        self, after_position: int, limit: int
    ) -> list[dict[str, Any]]:
        """Read under the caller's checked transaction and repeatable snapshot."""
        counter = await self._connection.fetchval(
            f"SELECT position FROM {self._counter} WHERE id = 1"  # noqa: S608 — validated table
        )
        _raise_if_cancelling()
        if type(counter) is not int or not 0 <= counter <= _MAX_POSITION:
            raise EventStoreError("Invalid publication counter")
        if after_position > counter:
            raise EventStoreError("Publication checkpoint is ahead of the feed")
        rows = await self._connection.fetch(
            f"SELECT f.position AS publication_position, e.global_sequence AS source_sequence, "  # noqa: S608 — validated tables
            "e.stream_id, e.stream_version, e.event_id, e.event_type, "
            "e.event_data, e.metadata, e.timestamp "
            f"FROM {self._feed} AS f JOIN {self._events} AS e "
            "ON e.global_sequence = f.source_sequence "
            "WHERE f.position > $1 ORDER BY f.position LIMIT $2",
            after_position,
            limit,
        )
        _raise_if_cancelling()
        result = [dict(row) for row in rows]
        previous = after_position
        if len(result) > limit:
            raise EventStoreError("Invalid PostgreSQL publication page")
        for row in result:
            position = row.get("publication_position")
            if (
                type(position) is not int
                or position != previous + 1
                or position > counter
            ):
                raise EventStoreError("Invalid PostgreSQL publication page")
            previous = position
        if len(result) < limit and previous != counter:
            raise EventStoreError("Invalid PostgreSQL publication page")
        return result

    async def audit(self) -> PublicationAudit:
        """Check retained source/feed mappings in one snapshot for reconciliation.

        Concurrent or still-uncommitted writers can change the answer immediately;
        this cannot detect events that disappeared before this snapshot.
        """
        async with self._lock:
            self._check_transaction()
            try:
                _raise_if_cancelling()
                async with self._connection.transaction(
                    isolation="read_committed", readonly=True
                ):
                    _raise_if_cancelling()
                    result = await self._audit_in_transaction()
                _raise_if_cancelling()
                return result
            except asyncio.CancelledError:
                self._terminate_after_cancellation()
                raise
            except EventStoreError:
                self._check_cancellation_after_error()
                raise
            except Exception:  # noqa: BLE001 — DB errors may include private event data
                self._check_cancellation_after_error()
                raise EventStoreError("PostgreSQL publication audit failed") from None

    async def _audit_in_transaction(self) -> PublicationAudit:
        """Audit in the caller's checked transaction."""
        row = await self._connection.fetchrow(
            f"SELECT (SELECT position FROM {self._counter} WHERE id = 1) AS counter, "  # noqa: S608 — validated tables
            f"(SELECT count(*) FROM {self._events}) AS source_count, "
            f"(SELECT count(*) FROM {self._feed}) AS feed_count, "
            f"(SELECT count(DISTINCT source_sequence) FROM {self._feed}) AS unique_sources, "
            f"(SELECT count(DISTINCT position) FROM {self._feed}) AS unique_positions, "
            f"(SELECT min(position) FROM {self._feed}) AS min_position, "
            f"(SELECT max(position) FROM {self._feed}) AS max_position, "
            f"(SELECT count(*) FROM {self._events} e WHERE NOT EXISTS "
            f"(SELECT 1 FROM {self._feed} f WHERE f.source_sequence = e.global_sequence)) AS pending, "
            f"(SELECT count(*) FROM {self._feed} f WHERE NOT EXISTS "
            f"(SELECT 1 FROM {self._events} e WHERE e.global_sequence = f.source_sequence)) AS orphaned"
        )
        _raise_if_cancelling()
        if row is None:
            raise EventStoreError("Invalid PostgreSQL publication audit")
        data = dict(row)
        names = (
            "counter",
            "source_count",
            "feed_count",
            "unique_sources",
            "unique_positions",
            "pending",
            "orphaned",
        )
        if any(type(data.get(k)) is not int or data[k] < 0 for k in names):
            raise EventStoreError("Invalid PostgreSQL publication audit")
        count = data["feed_count"]
        if (
            data["counter"] != count
            or data["unique_sources"] != count
            or data["unique_positions"] != count
            or data["orphaned"] != 0
            or data["source_count"] != count + data["pending"]
            or data["min_position"] != (1 if count else None)
            or data["max_position"] != (count if count else None)
        ):
            raise EventStoreError("Inconsistent PostgreSQL publication feed")
        return PublicationAudit(
            data["source_count"], count, data["pending"], data["counter"]
        )
