"""Processed-message markers; these are not atomic processing claims."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any

from quadkit.events.stores.base import AbstractIdempotencyStore
from quadkit.events.stores.identifiers import validate_table_name
from quadkit.primitives import clock as ambient_clock

if TYPE_CHECKING:
    from uuid import UUID


def _clock() -> float:
    value = ambient_clock.timestamp()
    if type(value) not in (int, float):
        raise RuntimeError("Invalid idempotency clock")
    try:
        if not math.isfinite(value):
            raise RuntimeError("Invalid idempotency clock")
        return float(value)
    except OverflowError:
        raise RuntimeError("Invalid idempotency clock") from None


def _deadline(expires_in: float | None) -> float | None:
    if expires_in is None:
        return None
    if type(expires_in) not in (int, float):
        raise ValueError("expires_in must be a positive finite number or None")
    try:
        if not math.isfinite(expires_in) or expires_in <= 0:
            raise ValueError("expires_in must be a positive finite number or None")
        now = _clock()
        deadline = now + expires_in
        if not math.isfinite(deadline) or deadline <= now:
            raise ValueError("expires_in produces an invalid deadline")
    except OverflowError:
        raise ValueError(
            "expires_in must be a positive finite number or None"
        ) from None
    return deadline


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise RuntimeError(
            "Invalid idempotency delete acknowledgement; outcome unknown"
        )
    return value


class SqlIdempotencyStore(AbstractIdempotencyStore):
    """Processed markers over a caller-owned asyncpg or aiosqlite connection.

    The table must have ``consumer_id`` and ``message_id`` text columns with a
    composite unique constraint and a nullable numeric Unix ``expires_at``.
    SQLite mutations commit the connection, including any other pending work.
    """

    def __init__(self, connection: Any, table_name: str = "event_idempotency") -> None:
        validate_table_name(table_name)
        self.connection = connection
        self.table_name = table_name

    def _is_asyncpg(self) -> bool:
        # Both aiosqlite and asyncpg expose execute; fetchval distinguishes
        # the supported direct connection shapes consistently across methods.
        return callable(getattr(self.connection, "fetchval", None))

    async def is_processed(self, consumer_id: str, message_id: str | UUID) -> bool:
        """Return whether a marker exists and is not expired."""
        now = _clock()
        if self._is_asyncpg():
            query = (
                f"SELECT 1 FROM {self.table_name} "  # noqa: S608 — validated identifier
                "WHERE consumer_id = $1 AND message_id = $2 "
                "AND (expires_at IS NULL OR expires_at > $3)"
            )
            val = await self.connection.fetchval(
                query, consumer_id, str(message_id), now
            )
        else:
            query = (
                f"SELECT 1 FROM {self.table_name} "  # noqa: S608 — validated identifier
                "WHERE consumer_id = ? AND message_id = ? "
                "AND (expires_at IS NULL OR expires_at > ?)"
            )
            cursor = await self.connection.execute(
                query, (consumer_id, str(message_id), now)
            )
            try:
                row = await cursor.fetchone()
            finally:
                await cursor.close()
            val = row[0] if row is not None else None
        if val is None:
            return False
        if type(val) is not int or val != 1:
            raise RuntimeError("Invalid idempotency read response")
        return True

    async def mark_processed(
        self, consumer_id: str, message_id: str | UUID, expires_in: float | None = None
    ) -> None:
        """Record a marker; a failed reply can follow a committed write."""
        expires_at = _deadline(expires_in)
        if self._is_asyncpg():
            query = (
                f"INSERT INTO {self.table_name} (consumer_id, message_id, expires_at) "  # noqa: S608 — validated identifier
                "VALUES ($1, $2, $3) ON CONFLICT (consumer_id, message_id) "
                "DO UPDATE SET expires_at = EXCLUDED.expires_at"
            )
            result = await self.connection.execute(
                query, consumer_id, str(message_id), expires_at
            )
            if type(result) is not str or result != "INSERT 0 1":
                raise RuntimeError(
                    "Invalid idempotency write acknowledgement; outcome unknown"
                )
        else:
            query = (
                f"INSERT INTO {self.table_name} (consumer_id, message_id, expires_at) "  # noqa: S608 — validated identifier
                "VALUES (?, ?, ?) ON CONFLICT (consumer_id, message_id) "
                "DO UPDATE SET expires_at = excluded.expires_at"
            )
            cursor = await self.connection.execute(
                query, (consumer_id, str(message_id), expires_at)
            )
            try:
                if type(cursor.rowcount) is not int or cursor.rowcount != 1:
                    raise RuntimeError(
                        "Invalid idempotency write acknowledgement; outcome unknown"
                    )
            finally:
                await cursor.close()
            await self.connection.commit()

    async def clear_expired(self) -> int:
        """Delete markers at or beyond their expiry; return affected rows."""
        now = _clock()
        if self._is_asyncpg():
            result = await self.connection.execute(
                f"DELETE FROM {self.table_name} WHERE expires_at IS NOT NULL AND expires_at <= $1",  # noqa: S608 — validated identifier
                now,
            )
            if type(result) is not str or not re.fullmatch(r"DELETE [0-9]+", result):
                raise RuntimeError(
                    "Invalid idempotency delete acknowledgement; outcome unknown"
                )
            digits = result[7:]
            if len(digits) > 19:
                raise RuntimeError(
                    "Invalid idempotency delete acknowledgement; outcome unknown"
                )
            return int(digits)
        cursor = await self.connection.execute(
            f"DELETE FROM {self.table_name} WHERE expires_at IS NOT NULL AND expires_at <= ?",  # noqa: S608 — validated identifier
            (now,),
        )
        try:
            count = _count(cursor.rowcount)
        finally:
            await cursor.close()
        await self.connection.commit()
        return count

    async def close(self) -> None:
        """Do not close the caller-owned connection."""


class InMemoryIdempotencyStore(AbstractIdempotencyStore):
    """Single-process processed markers; not a concurrent claim mechanism."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], float | None] = {}

    async def is_processed(self, consumer_id: str, message_id: str | UUID) -> bool:
        key = (consumer_id, str(message_id))
        if key not in self._entries:
            return False
        entry = self._entries[key]
        if entry is not None and entry <= _clock():
            del self._entries[key]
            return False
        return True

    async def mark_processed(
        self, consumer_id: str, message_id: str | UUID, expires_in: float | None = None
    ) -> None:
        expires_at = _deadline(expires_in)
        self._entries[(consumer_id, str(message_id))] = expires_at

    async def clear_expired(self) -> int:
        now = _clock()
        to_delete = [k for k, v in self._entries.items() if v is not None and v <= now]
        for key in to_delete:
            del self._entries[key]
        return len(to_delete)

    async def close(self) -> None:
        """Clear process-local markers."""
        self._entries.clear()
