"""SQL-based implementation of AbstractCheckpointStore (MF-03)."""

from __future__ import annotations

import math
from typing import Any

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.base import AbstractCheckpointStore
from quadkit.events.stores.identifiers import validate_table_name
from quadkit.primitives import clock as ambient_clock


def _validate_position(position: Any) -> int:
    if type(position) is not int or position < 0:
        raise EventStoreError("Checkpoint position must be a non-negative integer")
    return position


def _validate_lease_identity(name: str, owner: str) -> None:
    if not isinstance(name, str) or not name or not isinstance(owner, str) or not owner:
        raise ValueError("lease name and owner must be nonempty strings")


def _validate_lease(name: str, owner: str, timeout: float) -> None:
    _validate_lease_identity(name, owner)
    if type(timeout) not in (int, float):
        raise ValueError("lease timeout must be finite and positive")
    try:
        valid = math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("lease timeout must be finite and positive")


class SqlCheckpointStore(AbstractCheckpointStore):
    """SQL implementation of AbstractCheckpointStore for Postgres and SQLite."""

    def __init__(self, connection: Any, table_name: str = "event_checkpoints") -> None:
        validate_table_name(table_name)
        validate_table_name(f"{table_name}_locks")
        self.connection = connection
        self.table_name = table_name

    async def get_checkpoint(self, name: str) -> int:
        """Get checkpoint from database."""
        # Detect if it's asyncpg or aiosqlite
        is_asyncpg = hasattr(self.connection, "fetchval")

        if is_asyncpg:
            query = f"""
                SELECT position FROM {self.table_name}
                WHERE name = $1
            """  # noqa: S608 — table name validated at init
            row = await self.connection.fetchrow(query, name)
        else:
            query = f"""
                SELECT position FROM {self.table_name}
                WHERE name = ?
            """  # noqa: S608 — table name validated at init
            cursor = await self.connection.execute(query, (name,))
            row = await cursor.fetchone()

        if row is None:
            return 0
        try:
            if len(row) != 1:
                raise ValueError("wrong checkpoint row shape")
            position = row[0]
        except (IndexError, KeyError, TypeError, ValueError):
            raise EventStoreError("Invalid checkpoint row") from None
        return _validate_position(position)

    async def save_checkpoint(self, name: str, position: int) -> None:
        """Save an acknowledged position outside caller-owned transactions."""
        _validate_position(position)
        is_asyncpg = hasattr(self.connection, "fetchval")
        now = ambient_clock.now()

        if is_asyncpg:
            transaction_check = getattr(self.connection, "is_in_transaction", None)
            if not callable(transaction_check) or transaction_check() is not False:
                raise EventStoreError(
                    "PostgreSQL checkpoint requires an idle dedicated connection"
                )
            query = f"""
                INSERT INTO {self.table_name} (name, position, updated_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (name) DO UPDATE
                SET position = $2, updated_at = $3
            """  # noqa: S608 — table name validated at init
            status = await self.connection.execute(query, name, position, now)
            if type(status) is not str or status != "INSERT 0 1":
                raise EventStoreError("Invalid PostgreSQL checkpoint acknowledgement")
        else:
            if getattr(self.connection, "in_transaction", None) is not False:
                raise EventStoreError(
                    "SQLite checkpoint requires an idle dedicated connection"
                )
            query = f"""
                INSERT INTO {self.table_name} (name, position, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                position=excluded.position,
                updated_at=excluded.updated_at
            """  # noqa: S608 — table name validated at init
            try:
                cursor = await self.connection.execute(
                    query, (name, position, now.isoformat())
                )
                count = getattr(cursor, "rowcount", None)
                if type(count) is not int or count != 1:
                    raise EventStoreError("Invalid SQLite checkpoint acknowledgement")
                await self.connection.commit()
            except BaseException:
                try:
                    await self.connection.rollback()
                except Exception:  # noqa: BLE001 — preserve original exception
                    pass
                raise

    async def list_checkpoints(self) -> dict[str, int]:
        """List all checkpoints."""
        is_asyncpg = hasattr(self.connection, "fetch")

        if is_asyncpg:
            rows = await self.connection.fetch(
                f"SELECT name, position FROM {self.table_name}"  # noqa: S608 — table name validated at init
            )
        else:
            cursor = await self.connection.execute(
                f"SELECT name, position FROM {self.table_name}"  # noqa: S608 — table name validated at init
            )
            rows = await cursor.fetchall()

        if not isinstance(rows, list):
            raise EventStoreError("Invalid checkpoint list")
        result: dict[str, int] = {}
        for row in rows:
            try:
                if len(row) != 2:
                    raise ValueError("wrong checkpoint row shape")
                name, position = row[0], row[1]
            except (IndexError, KeyError, TypeError, ValueError):
                raise EventStoreError("Invalid checkpoint list") from None
            if type(name) is not str or name in result:
                raise EventStoreError("Invalid checkpoint list")
            result[name] = _validate_position(position)
        return result

    async def _delete_one(
        self,
        pg_query: str,
        sqlite_query: str,
        args: tuple[Any, ...],
        *,
        require_one: bool,
    ) -> None:
        """Validate a scoped delete before returning; zero is allowed only if requested."""
        if hasattr(self.connection, "fetchval"):
            transaction_check = getattr(self.connection, "is_in_transaction", None)
            if not callable(transaction_check) or transaction_check() is not False:
                raise EventStoreError(
                    "PostgreSQL deletion requires an idle dedicated connection"
                )
            status = await self.connection.execute(pg_query, *args)
            allowed = ("DELETE 1",) if require_one else ("DELETE 0", "DELETE 1")
            if type(status) is not str or status not in allowed:
                raise EventStoreError("Invalid PostgreSQL deletion acknowledgement")
            return
        if getattr(self.connection, "in_transaction", None) is not False:
            raise EventStoreError(
                "SQLite deletion requires an idle dedicated connection"
            )
        try:
            cursor = await self.connection.execute(sqlite_query, args)
            count = getattr(cursor, "rowcount", None)
            allowed_counts = (1,) if require_one else (0, 1)
            if type(count) is not int or count not in allowed_counts:
                raise EventStoreError("Invalid SQLite deletion acknowledgement")
            await self.connection.commit()
        except BaseException:
            try:
                await self.connection.rollback()
            except Exception:  # noqa: BLE001 — preserve original exception
                pass
            raise

    async def delete_checkpoint(self, name: str) -> None:
        """Delete a checkpoint, allowing an absent row without proving absence."""
        await self._delete_one(
            f"DELETE FROM {self.table_name} WHERE name = $1",  # noqa: S608 — validated table
            f"DELETE FROM {self.table_name} WHERE name = ?",  # noqa: S608 — validated table
            (name,),
            require_one=False,
        )

    async def acquire_lock(self, name: str, owner: str, timeout: float = 30.0) -> bool:
        """Attempt an atomic lease claim; the lease is not an effect fence."""
        _validate_lease(name, owner, timeout)
        is_asyncpg = hasattr(self.connection, "fetchval")
        now = ambient_clock.now()
        expires_at = now.timestamp() + timeout
        if not math.isfinite(expires_at):
            raise ValueError("lease expiration must be finite")

        if is_asyncpg:
            transaction_check = getattr(self.connection, "is_in_transaction", None)
            if not callable(transaction_check) or transaction_check() is not False:
                raise EventStoreError(
                    "PostgreSQL lease requires an idle dedicated connection"
                )
            # Postgres: upsert lease
            query = f"""
                INSERT INTO {self.table_name}_locks (name, owner, expires_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (name) DO UPDATE
                SET owner = $2, expires_at = $3
                WHERE {self.table_name}_locks.expires_at < $4 OR {self.table_name}_locks.owner = $2
                RETURNING name
            """  # noqa: S608 — table name validated at init
            val = await self.connection.fetchval(
                query, name, owner, expires_at, now.timestamp()
            )
            if val is not None and (type(val) is not str or val != name):
                raise EventStoreError("Invalid PostgreSQL lease acknowledgement")
            return val is not None and expires_at > ambient_clock.now().timestamp()
        # SQLite's check and mutation must be one statement. Do not commit an
        # existing caller transaction; the connection must be dedicated to this
        # store and not shared with concurrent operations.
        if getattr(self.connection, "in_transaction", None) is not False:
            raise EventStoreError("SQLite lease requires an idle dedicated connection")
        query = f"""
            INSERT INTO {self.table_name}_locks (name, owner, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                owner=excluded.owner, expires_at=excluded.expires_at
            WHERE {self.table_name}_locks.expires_at < ?
               OR {self.table_name}_locks.owner = excluded.owner
        """  # noqa: S608 — table name validated at init
        try:
            cursor = await self.connection.execute(
                query, (name, owner, expires_at, now.timestamp())
            )
            count = cursor.rowcount
            if type(count) is not int or count not in (0, 1):
                raise EventStoreError("Invalid SQLite lease acknowledgement")
            await self.connection.commit()
        except BaseException:
            # Even after rollback, a commit error or cancellation can have an
            # unknown outcome. Cleanup is best effort on the dedicated handle.
            try:
                await self.connection.rollback()
            except Exception:  # noqa: BLE001 — preserve the original error
                pass
            raise
        return count == 1 and expires_at > ambient_clock.now().timestamp()

    async def release_lock(self, name: str, owner: str) -> None:
        """Release exactly one owner-matched lease, or raise on a missing claim."""
        _validate_lease_identity(name, owner)
        await self._delete_one(
            f"DELETE FROM {self.table_name}_locks WHERE name = $1 AND owner = $2",  # noqa: S608 — validated table
            f"DELETE FROM {self.table_name}_locks WHERE name = ? AND owner = ?",  # noqa: S608 — validated table
            (name, owner),
            require_one=True,
        )


class InMemoryCheckpointStore(AbstractCheckpointStore):
    """In-memory implementation of AbstractCheckpointStore."""

    def __init__(self) -> None:
        self._checkpoints: dict[str, int] = {}
        self._locks: dict[str, tuple[str, float]] = {}

    async def get_checkpoint(self, name: str) -> int:
        return self._checkpoints.get(name, 0)

    async def save_checkpoint(self, name: str, position: int) -> None:
        self._checkpoints[name] = _validate_position(position)

    async def list_checkpoints(self) -> dict[str, int]:
        return dict(self._checkpoints)

    async def delete_checkpoint(self, name: str) -> None:
        self._checkpoints.pop(name, None)

    async def acquire_lock(self, name: str, owner: str, timeout: float = 30.0) -> bool:
        _validate_lease(name, owner, timeout)
        now = ambient_clock.now().timestamp()
        if not math.isfinite(now + timeout):
            raise ValueError("lease expiration must be finite")
        if name in self._locks:
            curr_owner, expires_at = self._locks[name]
            if curr_owner != owner and expires_at > now:
                return False

        self._locks[name] = (owner, now + timeout)
        return True

    async def release_lock(self, name: str, owner: str) -> None:
        _validate_lease_identity(name, owner)
        if name not in self._locks or self._locks[name][0] != owner:
            raise EventStoreError("Could not release checkpoint lease")
        del self._locks[name]
