"""Database-backed locking for cross-process task exclusion.

``LockManager`` and ``distributed_lock`` in :mod:`quadkit.tasks.concurrency.locking`
are process-local: a lock held by one instance is invisible to every other
instance, which the scheduler store documents as a limitation and asks callers
to work around with an external distributed lock. This module is that lock,
without a new dependency — it uses the database the application already has.

Design:
- One row per lock key. The row is the lock.
- ``acquire`` is a single ``INSERT ... ON CONFLICT DO UPDATE ... WHERE``
  statement and an affected-row acknowledgement, so the database chooses the
  winner. Each acquisition uses a fresh random ownership token.
- Locks expire (``locked_until``); handles can renew only while live and
  release only their own token. A renewal or acquisition delayed past its
  lease is rejected and cleanup is attempted.
- This is a lease, not a fencing token. Clock skew, pauses, expiry, database
  failures, cancellation and unfenced side effects can still allow overlap.
  A database failure can have an unknown outcome; reconcile before retrying.

Portability: only ``?`` placeholders are translated (via
:func:`quadkit.tasks.dialect.translate_placeholders`), and the statements use
constructs shared by SQLite and PostgreSQL. Table and column names are
configurable — an application that already has a lock table (for example from a
migration) points the manager at it instead of growing a second one.

Example:
    ```python
    manager = DatabaseLockManager(db, table="system_task_locks", key_column="type")
    async with manager.hold("log_cleanup", holder=instance_id, ttl_seconds=120) as lock:
        for batch in batches:
            await process(batch)
            if not await lock.renew():
                raise RuntimeError("Lock lease lost")
    ```
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import math
import re
import secrets
import socket
import time
from typing import Any, Protocol, Self
import uuid

from quadkit.contracts.data.sql.database import provider_dialect
from quadkit.logging import get_logger
from quadkit.tasks.dialect import translate_placeholders
from quadkit.tasks.exceptions import TaskLockHeldError

logger = get_logger(__name__)

__all__ = [
    "DatabaseLockHandle",
    "DatabaseLockManager",
    "LockSnapshot",
    "SqlExecutor",
    "default_holder_id",
]

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _identifier(name: str, *, role: str) -> str:
    """Validate a SQL identifier before it is interpolated into a statement.

    Table and column names cannot be bound as parameters, so they are
    interpolated; validating them keeps a configuration mistake from becoming
    an injection point.

    Args:
        name: Candidate identifier.
        role: What the identifier is (for the error message).

    Returns:
        The identifier, unchanged.

    Raises:
        ValueError: The name is not a plain SQL identifier.
    """
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"{role} must be a plain SQL identifier, got {name!r}")
    return name


def default_holder_id() -> str:
    """Return a diagnostic label for the current process.

    This label is not an ownership credential or an authorization boundary;
    each acquisition instead gets its own random token.

    Returns:
        A ``host:pid:random`` style identifier.
    """
    import os

    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _validate_ttl(ttl: float) -> None:
    if (
        isinstance(ttl, bool)
        or not isinstance(ttl, (int, float))
        or not math.isfinite(ttl)
        or ttl <= 0
    ):
        raise ValueError("ttl_seconds must be positive and finite")


@dataclass(frozen=True)
class LockSnapshot:
    """State of one lock key at a point in time.

    Attributes:
        key: The lock key.
        holder: Who holds it, or ``None`` when the row does not exist.
        expires_at: Epoch seconds at which the current hold lapses.
        held: Whether the key is held right now (row exists and has not expired).
        now: The clock reading the snapshot was taken at. Kept with the
            snapshot so the remaining TTL is derived from the same time source
            that set the expiry (the manager's clock, which tests may move).
    """

    key: str
    holder: str | None
    expires_at: float | None
    held: bool
    now: float = 0.0

    @property
    def ttl_remaining(self) -> float:
        """Seconds left before the hold lapses (``0.0`` when not held)."""
        if not self.held or self.expires_at is None:
            return 0.0
        return max(0.0, self.expires_at - self.now)


class SqlExecutor(Protocol):
    """Marker for the database providers this module accepts.

    Providers differ in how they run a statement with parameters, so the
    manager does not call one named method: it picks the first surface the
    provider offers, in this order,

    1. ``session()`` — an async context manager yielding a connection with
       ``exec_driver_sql(sql, params)``. A session with ``commit`` is committed
       after writes; otherwise the context manager must commit on exit;
    2. ``execute_modify(sql, params)`` / ``execute_query(sql, params)``
       (``quadkit-sql`` providers);
    3. ``execute(sql, params)`` — a duck-typed fallback for a provider that
       exposes a single raw-statement entry point.

    A provider with none of them raises :class:`TypeError` at the first
    statement, which is a louder failure than silently locking nothing.
    """


def _row_to_dict(row: Any) -> dict[str, Any]:
    """Normalise a result row to a dict.

    Providers hand back SQLAlchemy ``Row`` objects (``._mapping``), mappings, or
    plain dicts; the lock statements are the same either way, so the runner
    accepts all three rather than forcing a provider to change shape.

    Args:
        row: A row as returned by the provider.

    Returns:
        The row as a dict.
    """
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        return dict(mapping)
    return dict(row)


class _StatementRunner:
    """Runs statements through whichever surface the provider exposes."""

    def __init__(self, db: SqlExecutor) -> None:
        self._db: Any = db
        if callable(getattr(db, "session", None)):
            self._surface = "session"
        elif callable(getattr(db, "execute_modify", None)):
            self._surface = "quadkit_sql"
        elif callable(getattr(db, "execute", None)):
            self._surface = "execute"
        else:
            raise TypeError(
                "DatabaseLockManager needs a database provider with session(), "
                "execute_modify()/execute_query(), or execute(); got "
                f"{type(db).__name__}"
            )

    @property
    def surface(self) -> str:
        """Which provider surface is in use (for diagnostics and logging)."""
        return self._surface

    async def dialect(self) -> str:
        """Dialect name for placeholder translation, from the contract's rule.

        The lookup itself lives in
        :func:`~quadkit.contracts.data.sql.database.provider_dialect` so every
        store in the workspace answers the question the same way: the
        provider's declared ``database_type``, then the historical ``name``,
        then the driver's own ``dialect.name``, and SQLite last — whose ``?``
        style is what the statements are written in, so an unknown dialect
        degrades to the authoring style rather than corrupting it.

        Returns:
            A dialect name such as ``"sqlite"`` or ``"postgres"``.
        """
        return provider_dialect(self._db)

    async def run(self, sql: str, params: list[Any]) -> list[dict[str, Any]] | int:
        """Execute a statement, hiding provider details on an unknown outcome."""
        try:
            return await self._run(sql, params)
        except Exception:  # noqa: BLE001 — provider may have committed before failure
            raise RuntimeError("Database lock operation outcome is unknown") from None

    async def _run(self, sql: str, params: list[Any]) -> list[dict[str, Any]] | int:
        translated = translate_placeholders(sql, await self.dialect())
        reading = translated.lstrip().upper().startswith("SELECT")
        ddl = translated.lstrip().upper().startswith("CREATE")
        if self._surface == "session":
            async with self._db.session() as session:
                connection = getattr(session, "connection", None)
                conn = await connection() if callable(connection) else session
                result = await conn.exec_driver_sql(translated, tuple(params))
                if reading:
                    return [_row_to_dict(row) for row in result]
                affected = result.rowcount
                commit = getattr(session, "commit", None)
                if callable(commit):
                    await commit()
        elif self._surface == "quadkit_sql":
            if reading:
                result = await self._db.execute_query(translated, params)
                self._check_success(result)
                rows = getattr(result, "rows", None)
                if not isinstance(rows, list):
                    raise RuntimeError("Invalid database lock query result")
                return [_row_to_dict(row) for row in rows]
            result = await self._db.execute_modify(translated, params)
            self._check_success(result)
            affected = (
                result
                if type(result) is int
                else getattr(result, "affected_rows", None)
            )
            if affected is None:
                affected = getattr(result, "influenced_rows", None)
        else:
            result = await self._db.execute(translated, params)
            self._check_success(result)
            if reading:
                rows = (
                    result
                    if isinstance(result, list)
                    else getattr(result, "rows", None)
                )
                if not isinstance(rows, list):
                    raise RuntimeError("Invalid database lock query result")
                return [_row_to_dict(row) for row in rows]
            affected = (
                result
                if type(result) is int
                else getattr(result, "affected_rows", None)
            )
            if affected is None:
                affected = getattr(result, "rowcount", None)
            if affected is None:
                affected = getattr(result, "row_count", None)

        if ddl and affected == -1:
            return 0
        if type(affected) is not int or affected < 0:
            raise RuntimeError("Invalid database lock write result")
        return affected

    @staticmethod
    def _check_success(result: Any) -> None:
        """Reject explicit failed or malformed success envelopes."""
        if hasattr(result, "success") and result.success is not True:
            raise RuntimeError("Database lock operation failed")


class DatabaseLockHandle:
    """A held database lock.

    Obtained from :meth:`DatabaseLockManager.hold` or
    :meth:`DatabaseLockManager.acquire`. Renewal may fail, and a lease can
    expire while work is still running; callers must stop on lost ownership.
    Release makes the key available without waiting for expiry.
    """

    def __init__(
        self,
        manager: DatabaseLockManager,
        key: str,
        holder: str,
        token: str,
        ttl_seconds: float,
    ) -> None:
        """Create a handle (use the manager's methods, not this constructor).

        Args:
            manager: The manager that granted the lock.
            key: The lock key.
            holder: The diagnostic holder label.
            token: Unique ownership credential for this acquisition.
            ttl_seconds: How long each acquisition/renewal lasts.
        """
        self._manager = manager
        self.key = key
        self.holder = holder
        self.ttl_seconds = ttl_seconds
        self._token = token
        self._released = False
        self._operation_lock = asyncio.Lock()

    async def renew(self, ttl_seconds: float | None = None) -> bool:
        """Extend the hold, if this handle still owns the key.

        Args:
            ttl_seconds: New lifetime in seconds (defaults to the original).

        Returns:
            ``True`` when the hold was extended. ``False`` means the lock was
            lost (expired and taken over, or released); callers should stop
            work that requires exclusivity rather than retry blindly.
        """
        async with self._operation_lock:
            if self._released:
                return False
            ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
            return await self._manager._renew(self.key, self._token, ttl)

    async def release(self) -> bool:
        """Release this token's row; an error leaves the outcome unknown."""
        async with self._operation_lock:
            if self._released:
                return False
            removed = await self._manager._release(self.key, self._token)
            self._released = True
            return removed

    async def __aenter__(self) -> Self:
        """Enter the context with the lock already held.

        Returns:
            This handle.
        """
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Release the key when the context exits.

        Args:
            *exc_info: Exception details, unused — the lock is released whether
                the block succeeded or failed.
        """
        await self.release()


class DatabaseLockManager:
    """Exclusive, expiring locks over a database table.

    Args:
        db: Database provider (see :class:`SqlExecutor` for the accepted
            surfaces).
        table: Lock table name.
        key_column: Column holding the lock key (primary key).
        holder_column: Column holding the current diagnostic holder label.
        token_column: Column holding the unique acquisition token.
        until_column: Column holding the expiry, in epoch seconds.
        updated_column: Column holding the last write time, in epoch seconds.
        extra_columns: Additional columns written on acquisition (for example a
            ``task_id`` column that an existing table requires). Values are
            passed to :meth:`acquire` as keyword arguments.
        clock: Time source, injectable for tests.
        ensure_table: Create the table when missing. Applications that own the
            schema through migrations may pass ``False`` to keep start-up
            read-only.

    Raises:
        ValueError: A table or column name is not a plain SQL identifier.
        TypeError: The provider exposes none of the supported surfaces.
    """

    def __init__(
        self,
        db: SqlExecutor,
        *,
        table: str = "quadkit_task_locks",
        key_column: str = "lock_key",
        holder_column: str = "locked_by",
        token_column: str = "owner_token",  # noqa: S107 — SQL column name, not a credential
        until_column: str = "locked_until",
        updated_column: str = "updated_at",
        extra_columns: Iterable[str] = (),
        clock: Callable[[], float] = time.time,
        ensure_table: bool = True,
    ) -> None:
        self._table = _identifier(table, role="table")
        self._key_column = _identifier(key_column, role="key_column")
        self._holder_column = _identifier(holder_column, role="holder_column")
        self._token_column = _identifier(token_column, role="token_column")
        self._until_column = _identifier(until_column, role="until_column")
        self._updated_column = _identifier(updated_column, role="updated_column")
        self._extra_columns = tuple(
            _identifier(c, role="extra_columns") for c in extra_columns
        )
        columns = (
            self._key_column,
            self._holder_column,
            self._token_column,
            self._until_column,
            self._updated_column,
            *self._extra_columns,
        )
        if len({column.casefold() for column in columns}) != len(columns):
            raise ValueError("Lock columns must be distinct")
        self._clock = clock
        self._ensure_table = ensure_table
        self._runner = _StatementRunner(db)
        self._table_ready = False

    @property
    def table(self) -> str:
        """The lock table this manager writes to."""
        return self._table

    @property
    def surface(self) -> str:
        """Which provider surface statements are executed through."""
        return self._runner.surface

    def _qualified(self) -> str:
        return self._table

    def _now(self) -> float:
        now = self._clock()
        if (
            not isinstance(now, (int, float))
            or isinstance(now, bool)
            or not math.isfinite(now)
        ):
            raise RuntimeError("Invalid database lock clock")
        return float(now)

    async def ensure_table(self) -> None:
        """Create the lock table when it does not exist.

        The DDL uses a text primary key, token, holder label and fractional
        epoch timestamps, and works on SQLite and PostgreSQL. Existing tables
        are not migrated; provision the token column and compatible timestamps
        before use. Set ``ensure_table=False`` for migration-managed tables.
        """
        if self._table_ready or not self._ensure_table:
            return
        columns = ",\n    ".join(
            [
                f"{self._key_column} TEXT NOT NULL PRIMARY KEY",
                f"{self._holder_column} TEXT NOT NULL",
                f"{self._token_column} TEXT NOT NULL",
                f"{self._until_column} DOUBLE PRECISION NOT NULL",
                f"{self._updated_column} DOUBLE PRECISION NOT NULL",
                *[f"{column} TEXT" for column in self._extra_columns],
            ]
        )
        await self._runner.run(
            f"CREATE TABLE IF NOT EXISTS {self._qualified()} (\n    {columns}\n)", []
        )
        self._table_ready = True

    async def acquire(
        self,
        key: str,
        holder: str,
        ttl_seconds: float = 60.0,
        **extra: Any,
    ) -> DatabaseLockHandle | None:
        """Claim a key for ``holder``, taking it over if the previous hold expired.

        Args:
            key: The lock key.
            holder: Holder id (see :func:`default_holder_id`).
            ttl_seconds: How long the claim lasts without renewal.
            **extra: Values for the configured ``extra_columns``.

        Returns:
            A token-bearing handle on acquisition, or ``None`` on contention
            or when the write finishes after its own lease has expired.

        Raises:
            ValueError: An unknown extra column was passed, or the TTL is not
                positive.
        """
        _validate_ttl(ttl_seconds)
        unknown = set(extra) - set(self._extra_columns)
        if unknown:
            raise ValueError(
                f"unknown lock columns {sorted(unknown)}; declare them in extra_columns"
            )
        missing = [column for column in self._extra_columns if column not in extra]
        if missing:
            # The table declares these columns, often NOT NULL: writing the row
            # without them would fail inside the database instead.
            raise ValueError(f"extra columns {missing} must be provided on acquire()")

        if (
            not isinstance(key, str)
            or not key
            or not isinstance(holder, str)
            or not holder
        ):
            raise ValueError("key and holder must be nonempty strings")
        await self.ensure_table()
        now = self._now()
        until = now + ttl_seconds
        if not math.isfinite(until):
            raise ValueError("ttl_seconds produces an invalid expiry")
        token = secrets.token_hex(32)

        columns = [
            self._key_column,
            self._holder_column,
            self._token_column,
            self._until_column,
            self._updated_column,
            *self._extra_columns,
        ]
        placeholders = ", ".join("?" for _ in columns)
        assignments = ", ".join(
            [
                f"{self._holder_column} = excluded.{self._holder_column}",
                f"{self._token_column} = excluded.{self._token_column}",
            ]
            + [f"{column} = excluded.{column}" for column in self._extra_columns]
            + [
                f"{self._until_column} = excluded.{self._until_column}",
                f"{self._updated_column} = excluded.{self._updated_column}",
            ]
        )
        values: list[Any] = [
            key,
            holder,
            token,
            until,
            now,
            *[extra[column] for column in self._extra_columns],
        ]
        # The database decides the winner; a holder label is not an ownership token.
        sql = (
            f"INSERT INTO {self._qualified()} ({', '.join(columns)})\n"
            f"VALUES ({placeholders})\n"
            f"ON CONFLICT ({self._key_column}) DO UPDATE SET {assignments}\n"
            f"WHERE {self._qualified()}.{self._until_column} <= ?"
        )
        affected = await self._runner.run(sql, [*values, now])
        if type(affected) is not int or affected not in (0, 1):
            raise RuntimeError("Invalid database lock write result")
        if affected == 0:
            return None
        if self._now() >= until:
            # A blocked write may finish after its own lease expired. Remove
            # only this token and never hand out an already-expired handle.
            await self._release(key, token)
            return None
        return DatabaseLockHandle(self, key, holder, token, ttl_seconds)

    async def _renew(self, key: str, token: str, ttl_seconds: float) -> bool:
        """Extend a live claim only for its unique acquisition token."""
        _validate_ttl(ttl_seconds)
        await self.ensure_table()
        rows = await self._runner.run(
            f"SELECT {self._until_column} AS expires_at FROM {self._qualified()} "
            f"WHERE {self._key_column} = ? AND {self._token_column} = ?",
            [key, token],
        )
        if not isinstance(rows, list):
            raise TypeError("Invalid database lock query result")
        if not rows:
            return False
        raw_expiry = rows[0].get("expires_at")
        if raw_expiry is None:
            raise RuntimeError("Invalid database lock row")
        try:
            previous_expiry = float(raw_expiry)
        except (TypeError, ValueError, OverflowError):
            raise RuntimeError("Invalid database lock row") from None
        if not math.isfinite(previous_expiry):
            raise RuntimeError("Invalid database lock row")
        now = self._now()
        if now >= previous_expiry:
            return False
        until = now + ttl_seconds
        if not math.isfinite(until):
            raise ValueError("ttl_seconds produces an invalid expiry")
        affected = await self._runner.run(
            f"UPDATE {self._qualified()} SET {self._until_column} = ?, {self._updated_column} = ? "
            f"WHERE {self._key_column} = ? AND {self._token_column} = ? AND {self._until_column} > ?",
            [until, now, key, token, now],
        )
        if type(affected) is not int or affected not in (0, 1):
            raise RuntimeError("Invalid database lock write result")
        if affected == 1 and self._now() >= min(previous_expiry, until):
            # The UPDATE may have waited past expiry after evaluating its
            # predicate. Do not report a renewed lease; clear our token only.
            await self._release(key, token)
            return False
        return affected == 1

    async def _release(self, key: str, token: str) -> bool:
        """Delete only the row matching this acquisition's token."""
        await self.ensure_table()
        affected = await self._runner.run(
            f"DELETE FROM {self._qualified()} WHERE {self._key_column} = ? AND {self._token_column} = ?",
            [key, token],
        )
        if type(affected) is not int or affected not in (0, 1):
            raise RuntimeError("Invalid database lock write result")
        return affected == 1

    async def snapshot(self, key: str) -> LockSnapshot:
        """Read the current state of a key.

        Args:
            key: The lock key.

        Returns:
            A :class:`LockSnapshot`; ``holder`` is ``None`` when the key is
            free (no row), and ``held`` is ``False`` for a row whose hold has
            expired.
        """
        await self.ensure_table()
        rows = await self._runner.run(
            f"SELECT {self._holder_column} AS holder, {self._until_column} AS expires_at "
            f"FROM {self._qualified()} WHERE {self._key_column} = ?",
            [key],
        )
        now = self._now()
        if not isinstance(rows, list):
            raise TypeError("Invalid database lock query result")
        if not rows:
            return LockSnapshot(
                key=key, holder=None, expires_at=None, held=False, now=now
            )

        holder = rows[0].get("holder")
        expires_at = rows[0].get("expires_at")
        if not isinstance(holder, str) or not holder or expires_at is None:
            raise RuntimeError("Invalid database lock row")
        try:
            expiry = float(expires_at)
        except (TypeError, ValueError, OverflowError):
            raise RuntimeError("Invalid database lock row") from None
        if not math.isfinite(expiry):
            raise RuntimeError("Invalid database lock row")
        held = expiry > now
        return LockSnapshot(
            key=key,
            holder=holder,
            expires_at=expiry,
            held=held,
            now=now,
        )

    @asynccontextmanager
    async def hold(
        self,
        key: str,
        *,
        holder: str | None = None,
        ttl_seconds: float = 60.0,
        **extra: Any,
    ) -> AsyncGenerator[DatabaseLockHandle, None]:
        """Hold a key for the duration of a block, or fail loudly.

        A failed acquisition raises instead of yielding. The lease may still
        expire after acquisition or while the block is running.

        Args:
            key: The lock key.
            holder: Holder id (a process identity is generated when omitted).
            ttl_seconds: How long each claim lasts; call ``renew()`` on the
                handle for work that can outlive it.
            **extra: Values for the configured ``extra_columns``.

        Yields:
            The held :class:`DatabaseLockHandle`.

        Raises:
            TaskLockHeldError: The key is held by another holder.
        """
        owner = holder or default_holder_id()
        handle = await self.acquire(key, owner, ttl_seconds, **extra)
        if handle is None:
            snapshot = await self.snapshot(key)
            raise TaskLockHeldError(
                f"Lock {key!r} is held by another instance",
                details={
                    "key": key,
                    "holder": snapshot.holder,
                    "ttl_remaining": round(snapshot.ttl_remaining, 3),
                },
                hint="Wait for the holder to finish (or for its lock to expire), then retry.",
            )

        try:
            yield handle
        finally:
            await handle.release()

    async def acquire_or_wait(
        self,
        key: str,
        *,
        holder: str | None = None,
        ttl_seconds: float = 60.0,
        wait_seconds: float = 0.0,
        poll_interval: float = 0.5,
        **extra: Any,
    ) -> DatabaseLockHandle:
        """Acquire a key, optionally waiting for a holder to finish.

        Args:
            key: The lock key.
            holder: Holder id (a process identity is generated when omitted).
            ttl_seconds: How long each claim lasts.
            wait_seconds: How long to keep retrying before giving up
                (``0`` = single attempt).
            poll_interval: Delay between attempts.
            **extra: Values for the configured ``extra_columns``.

        Returns:
            The held handle, which the caller must ``release()``.

        Raises:
            TaskLockHeldError: The key was still held when ``wait_seconds``
                elapsed.
        """
        if (
            isinstance(wait_seconds, bool)
            or not isinstance(wait_seconds, (int, float))
            or not math.isfinite(wait_seconds)
            or wait_seconds < 0
        ):
            raise ValueError("wait_seconds must be nonnegative and finite")
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
            or not math.isfinite(poll_interval)
            or poll_interval <= 0
        ):
            raise ValueError("poll_interval must be positive and finite")
        owner = holder or default_holder_id()
        # The wait deadline is measured with the monotonic clock, not the
        # injectable one: a timeout must not be extendable by a clock that the
        # caller (or a test) can move.
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            handle = await self.acquire(key, owner, ttl_seconds, **extra)
            if handle is not None:
                return handle
            if time.monotonic() >= deadline:
                snapshot = await self.snapshot(key)
                raise TaskLockHeldError(
                    f"Lock {key!r} is still held after waiting {wait_seconds}s",
                    details={
                        "key": key,
                        "holder": snapshot.holder,
                        "ttl_remaining": round(snapshot.ttl_remaining, 3),
                    },
                    hint="Increase wait_seconds, or check whether the holder crashed "
                    "(its lock expires at locked_until).",
                )
            await asyncio.sleep(
                min(poll_interval, max(0.0, deadline - time.monotonic()))
            )

    @asynccontextmanager
    async def guard(
        self,
        key: str,
        *,
        holder: str | None = None,
        ttl_seconds: float = 60.0,
        skip_on_contention: bool = True,
        **extra: Any,
    ) -> AsyncGenerator[DatabaseLockHandle | None, None]:
        """Run a block only when the key is free, skipping it otherwise.

        This is the shape scheduled work wants: a second instance arriving at
        the same cron tick should do nothing rather than queue behind the
        first. When ``skip_on_contention`` is ``False`` the behaviour matches
        :meth:`hold` and raises instead.

        Args:
            key: The lock key.
            holder: Holder id (a process identity is generated when omitted).
            ttl_seconds: How long each claim lasts.
            skip_on_contention: Yield ``None`` instead of raising.
            **extra: Values for the configured ``extra_columns``.

        Yields:
            The handle, or ``None`` when another instance holds the key and
            ``skip_on_contention`` is set.

        Raises:
            TaskLockHeldError: The key is held and ``skip_on_contention`` is
                ``False``.
        """
        owner = holder or default_holder_id()
        handle = await self.acquire(key, owner, ttl_seconds, **extra)
        if handle is None:
            if not skip_on_contention:
                snapshot = await self.snapshot(key)
                raise TaskLockHeldError(
                    f"Lock {key!r} is held by another instance",
                    details={"key": key, "holder": snapshot.holder},
                    hint="Retry after the holder finishes or its lock expires.",
                )
            logger.debug("db_lock.skipped", key=key, table=self._table)
            yield None
            return

        try:
            yield handle
        finally:
            await handle.release()

    def describe(self, extras: Mapping[str, object] | None = None) -> dict[str, object]:
        """Return a log-friendly description of this manager's configuration.

        Args:
            extras: Optional extra columns to include in the result.

        Returns:
            A dict with the table, columns and provider surface.
        """
        description: dict[str, object] = {
            "table": self._table,
            "key_column": self._key_column,
            "holder_column": self._holder_column,
            "token_column": self._token_column,
            "until_column": self._until_column,
            "extra_columns": list(self._extra_columns),
            "surface": self._runner.surface,
        }
        if extras:
            description["config"] = dict(extras)
        return description
