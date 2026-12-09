"""PostgreSQL-backed async secret store; values are stored in plaintext."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from quadkit.sql.stores._identifiers import validate_table_name
from quadkit.sql.stores._provider_results import rows_from, validate_keys

if TYPE_CHECKING:
    from quadkit.contracts import DatabaseProviderProtocol


class DatabaseSecretStore:
    """Store named secrets using the provider contract, without encryption.

    Use a dedicated secret manager for encryption, rotation and access control.
    """

    def __init__(
        self,
        db_provider: DatabaseProviderProtocol,
        table_name: str = "secrets",
        auto_create_tables: bool = True,
    ) -> None:
        self._db = db_provider
        self._table_name = validate_table_name(table_name)
        self._auto_create = auto_create_tables
        self._table_ensured = False
        self._schema_lock = asyncio.Lock()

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
                "name TEXT PRIMARY KEY, value TEXT NOT NULL, "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            if rows_from(result):
                raise RuntimeError("Invalid SQL store table initialization response")
            self._table_ensured = True

    async def get(self, name: str) -> str | None:
        return (await self.get_bulk(name)).get(name)

    async def get_bulk(self, *names: str) -> dict[str, str]:
        if not names:
            return {}
        await self._ensure_table()
        placeholders = ", ".join(f"${i}" for i in range(1, len(names) + 1))
        result = await self._db.execute_query(
            f"SELECT name, value FROM {self._table_name} WHERE name IN ({placeholders})",  # noqa: S608 — validated identifier and generated placeholders
            list(names),
        )
        rows = rows_from(result)
        validate_keys(rows, "name", set(names))
        values: dict[str, str] = {}
        for row in rows:
            value = row.get("value")
            if not isinstance(value, str):
                raise RuntimeError("Invalid SQL secret value")  # noqa: TRY004 — malformed provider response
            values[row["name"]] = value
        return values

    async def set(self, name: str, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("secret value must be a string")
        await self._ensure_table()
        result = await self._db.execute_query(
            f"INSERT INTO {self._table_name} AS current_secret (name, value) VALUES ($1, $2) "  # noqa: S608 — validated identifier
            "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = clock_timestamp() RETURNING name, value = $2 AS value_matches",
            [name, value],
        )
        rows = rows_from(result)
        if (
            validate_keys(rows, "name", {name}) != {name}
            or rows[0].get("value_matches") is not True
        ):
            raise RuntimeError(
                "SQL secret write not acknowledged; outcome may be unknown"
            )

    async def delete(self, name: str) -> None:
        await self._ensure_table()
        result = await self._db.execute_query(
            f"DELETE FROM {self._table_name} WHERE name = $1 RETURNING name",  # noqa: S608 — validated identifier
            [name],
        )
        validate_keys(rows_from(result), "name", {name})


__all__ = ["DatabaseSecretStore"]
