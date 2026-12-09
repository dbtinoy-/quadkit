"""PostgreSQL-backed state store using the database provider contract."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from quadkit import serialization as json
from quadkit.sql.stores._identifiers import validate_table_name
from quadkit.sql.stores._provider_results import rows_from, validate_keys

if TYPE_CHECKING:
    from quadkit.contracts import DatabaseProviderProtocol


class DatabaseStateStore:
    """PostgreSQL JSON state with database-clock expiry and provider results.

    Values are stored as JSON text. The table must have a primary key on
    ``key``. Expired rows are hidden, but are not automatically removed.
    """

    def __init__(
        self,
        db_provider: DatabaseProviderProtocol,
        table_name: str = "app_state",
        auto_create_tables: bool = True,
    ) -> None:
        self._db = db_provider
        self._table_name = validate_table_name(table_name)
        self._auto_create = auto_create_tables
        self._table_ensured = False
        self._schema_lock = asyncio.Lock()

    @staticmethod
    def _validate_ttl(ttl: int | None) -> None:
        if ttl is not None and (type(ttl) is not int or not 0 < ttl <= 2_147_483_647):
            raise ValueError(
                "ttl must be None or a positive integer within PostgreSQL range"
            )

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
                "key TEXT PRIMARY KEY, value TEXT NOT NULL, expires_at TIMESTAMPTZ, "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
            )
            if rows_from(result):
                raise RuntimeError("Invalid SQL store table initialization response")
            self._table_ensured = True

    async def get(self, key: str) -> Any | None:
        values = await self.get_many([key])
        return values.get(key)

    async def get_many(self, keys: list[str]) -> dict[str, Any]:
        if not keys:
            return {}
        await self._ensure_table()
        placeholders = ", ".join(f"${i}" for i in range(1, len(keys) + 1))
        result = await self._db.execute_query(
            f"SELECT key, value FROM {self._table_name} WHERE key IN ({placeholders}) "  # noqa: S608 — validated identifier and generated placeholders
            "AND (expires_at IS NULL OR expires_at > clock_timestamp())",
            list(keys),
        )
        rows = rows_from(result)
        validate_keys(rows, "key", set(keys))
        values: dict[str, Any] = {}
        for row in rows:
            raw = row.get("value")
            if not isinstance(raw, (str, bytes)):
                raise RuntimeError("Invalid SQL state value")  # noqa: TRY004 — malformed provider response
            try:
                values[row["key"]] = json.loads(raw)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise RuntimeError("Invalid SQL state value") from exc
        return values

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        await self.set_many({key: value}, ttl)

    async def set_many(self, items: dict[str, Any], ttl: int | None = None) -> None:
        """Serialize first, then atomically upsert all values in one statement."""
        self._validate_ttl(ttl)
        if not items:
            return
        params: list[Any] = [ttl]
        groups: list[str] = []
        encoded: dict[str, str] = {}
        for key, value in items.items():
            encoded[key] = json.dumps_str(value)
            params.extend([key, encoded[key]])
            i = len(params) - 1
            groups.append(
                f"(${i}, ${i + 1}, CASE WHEN $1::double precision IS NULL THEN NULL ELSE clock_timestamp() + make_interval(secs => $1::double precision) END)"
            )
        await self._ensure_table()
        result = await self._db.execute_query(
            f"INSERT INTO {self._table_name} AS current_state (key, value, expires_at) VALUES "  # noqa: S608 — validated identifier and generated placeholders
            + ", ".join(groups)
            + " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
            "expires_at = CASE WHEN $1::double precision IS NULL THEN NULL ELSE clock_timestamp() + make_interval(secs => $1::double precision) END, "
            "updated_at = clock_timestamp() RETURNING key, value, "
            "CASE WHEN $1::double precision IS NULL THEN expires_at IS NULL "
            "ELSE expires_at > clock_timestamp() AND expires_at <= clock_timestamp() + make_interval(secs => $1::double precision) END AS expiry_valid",
            params,
        )
        rows = rows_from(result)
        if validate_keys(rows, "key", set(items)) != set(items) or any(
            row.get("value") != encoded[row["key"]]
            or row.get("expiry_valid") is not True
            for row in rows
        ):
            raise RuntimeError(
                "SQL state write not fully acknowledged; outcome may be unknown"
            )

    async def delete(self, key: str) -> bool:
        await self._ensure_table()
        result = await self._db.execute_query(
            f"DELETE FROM {self._table_name} WHERE key = $1 "  # noqa: S608 — validated identifier
            "AND (expires_at IS NULL OR expires_at > clock_timestamp()) RETURNING key",
            [key],
        )
        return bool(validate_keys(rows_from(result), "key", {key}))

    async def exists(self, key: str) -> bool:
        await self._ensure_table()
        result = await self._db.execute_query(
            f"SELECT key FROM {self._table_name} WHERE key = $1 "  # noqa: S608 — validated identifier
            "AND (expires_at IS NULL OR expires_at > clock_timestamp())",
            [key],
        )
        return bool(validate_keys(rows_from(result), "key", {key}))

    async def expire(self, key: str, ttl: int) -> bool:
        self._validate_ttl(ttl)
        if ttl is None:
            raise ValueError("ttl must be a positive integer")
        await self._ensure_table()
        result = await self._db.execute_query(
            f"UPDATE {self._table_name} SET expires_at = clock_timestamp() + make_interval(secs => $2::double precision), updated_at = clock_timestamp() "  # noqa: S608 — validated identifier
            "WHERE key = $1 AND (expires_at IS NULL OR expires_at > clock_timestamp()) "
            "RETURNING key, expires_at > clock_timestamp() AND "
            "expires_at <= clock_timestamp() + make_interval(secs => $2::double precision) AS expiry_valid",
            [key, ttl],
        )
        rows = rows_from(result)
        changed = bool(validate_keys(rows, "key", {key}))
        if changed and rows[0].get("expiry_valid") is not True:
            raise RuntimeError(
                "SQL state expiry not acknowledged; outcome may be unknown"
            )
        return changed

    async def ttl(self, key: str) -> int:
        await self._ensure_table()
        result = await self._db.execute_query(
            f"SELECT key, CASE WHEN expires_at IS NULL THEN -1 ELSE GREATEST(0, floor(extract(epoch FROM (expires_at - clock_timestamp())))) END AS remaining FROM {self._table_name} "  # noqa: S608 — validated identifier
            "WHERE key = $1 AND (expires_at IS NULL OR expires_at > clock_timestamp())",
            [key],
        )
        rows = rows_from(result)
        if not validate_keys(rows, "key", {key}):
            return -2
        remaining = rows[0].get("remaining")
        if remaining is None:
            raise RuntimeError("Invalid SQL state TTL")
        try:
            seconds = int(remaining)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("Invalid SQL state TTL") from exc
        if isinstance(remaining, bool) or remaining != seconds or seconds < -1:
            raise RuntimeError("Invalid SQL state TTL")
        return seconds


__all__ = ["DatabaseStateStore"]
