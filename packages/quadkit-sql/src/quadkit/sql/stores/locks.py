"""PostgreSQL-backed expiring lock store using the provider result contract."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from quadkit.sql.stores._identifiers import validate_table_name

if TYPE_CHECKING:
    from quadkit.contracts import DatabaseProviderProtocol


class DatabaseLockStore:
    """PostgreSQL lock leases with atomic insert/reclaim and owner checks.

    Owners are caller-provided identifiers, not fencing tokens. Callers must
    use unique owners for each lease and fence protected external effects.
    """

    def __init__(
        self,
        db_provider: DatabaseProviderProtocol,
        table_name: str = "locks",
        auto_create_tables: bool = True,
    ) -> None:
        self._db = db_provider
        self._table_name = validate_table_name(table_name)
        self._auto_create = auto_create_tables
        self._table_ensured = False
        self._schema_lock = asyncio.Lock()

    @staticmethod
    def _validate_owner(owner: str) -> None:
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner must be a non-empty string")

    @classmethod
    def _validate_ttl(cls, owner: str, ttl: int) -> None:
        cls._validate_owner(owner)
        if type(ttl) is not int or not 0 < ttl <= 2_147_483_647:
            raise ValueError("ttl must be a positive integer within PostgreSQL range")

    @staticmethod
    def _changed(result: Any) -> bool:
        if (
            getattr(result, "success", None) is not True
            or type(getattr(result, "row_count", None)) is not int
            or result.row_count not in (0, 1)
        ):
            raise RuntimeError("Invalid lock write acknowledgement; outcome unknown")
        rows = getattr(result, "rows", None)
        if not isinstance(rows, list) or len(rows) != result.row_count:
            raise RuntimeError("Invalid lock write acknowledgement; outcome unknown")
        return bool(result.row_count == 1)

    @classmethod
    def _owned_change(cls, result: Any, lock_name: str) -> bool:
        changed = cls._changed(result)
        if changed and (
            not isinstance(result.rows[0], dict)
            or result.rows[0].get("lock_name") != lock_name
        ):
            raise RuntimeError("Invalid lock write acknowledgement; outcome unknown")
        return changed

    async def _ensure_table(self) -> None:
        if not self._auto_create or self._table_ensured:
            return
        async with self._schema_lock:
            # Re-read under the lock: another coroutine may have created the
            # table while we awaited it. The bool-typed local defeats mypy's
            # narrowing (which cannot see cross-coroutine mutation).
            ensured: bool = self._table_ensured
            if ensured:
                return
            result = await self._db.execute_query(
                f"CREATE TABLE IF NOT EXISTS {self._table_name} ("  # noqa: S608 — validated identifier
                "lock_name TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                "expires_at TIMESTAMPTZ NOT NULL)"
            )
            if getattr(result, "success", None) is not True:
                raise RuntimeError("Lock table initialization failed")
            self._table_ensured = True

    async def acquire(self, lock_name: str, owner: str, ttl: int) -> bool:
        """Atomically acquire an absent or expired lease using database time."""
        self._validate_ttl(owner, ttl)
        await self._ensure_table()
        result = await self._db.execute_query(
            f"INSERT INTO {self._table_name} AS current_lock (lock_name, owner, expires_at) "  # noqa: S608 — validated identifier
            "VALUES ($1, $2, clock_timestamp() + make_interval(secs => $3::double precision)) "
            "ON CONFLICT (lock_name) DO UPDATE SET "
            "owner = EXCLUDED.owner, "
            "expires_at = clock_timestamp() + make_interval(secs => $3::double precision) "
            "WHERE current_lock.expires_at <= clock_timestamp() "
            "RETURNING lock_name = $1 AND owner = $2 AND expires_at > clock_timestamp() AS lease_live",
            [lock_name, owner, ttl],
        )
        changed = self._changed(result)
        rows = getattr(result, "rows", None)
        if not isinstance(rows, list) or len(rows) != int(changed):
            raise RuntimeError("Invalid lock acknowledgement; outcome unknown")
        if not changed:
            return False
        if not isinstance(rows[0], dict) or rows[0].get("lease_live") is not True:
            raise RuntimeError(
                "Invalid or expired lock acknowledgement; outcome unknown"
            )
        return True

    async def release(self, lock_name: str, owner: str) -> bool:
        """Delete only a currently live lease owned by *owner*."""
        self._validate_owner(owner)
        await self._ensure_table()
        result = await self._db.execute_query(
            f"DELETE FROM {self._table_name} "  # noqa: S608 — validated identifier
            "WHERE lock_name = $1 AND owner = $2 AND expires_at > clock_timestamp() "
            "RETURNING lock_name",
            [lock_name, owner],
        )
        return self._owned_change(result, lock_name)

    async def extend(self, lock_name: str, owner: str, ttl: int) -> bool:
        """Renew only a currently live lease owned by *owner*."""
        self._validate_ttl(owner, ttl)
        await self._ensure_table()
        result = await self._db.execute_query(
            f"UPDATE {self._table_name} "  # noqa: S608 — validated identifier
            "SET expires_at = clock_timestamp() + make_interval(secs => $3::double precision) "
            "WHERE lock_name = $1 AND owner = $2 AND expires_at > clock_timestamp() "
            "RETURNING lock_name",
            [lock_name, owner, ttl],
        )
        return self._owned_change(result, lock_name)


__all__ = ["DatabaseLockStore"]
