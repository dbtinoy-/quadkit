"""Database-backed content-addressed checkpoint store.

Uses ``DatabaseProviderProtocol`` from ``quadkit-contracts`` to persist
content-addressed checkpoint entries in a SQL table.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
import re
import time
from typing import TYPE_CHECKING, Any

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.serialization import dumps, loads
from quadkit.workflow.dialect import translate_placeholders

if TYPE_CHECKING:
    from quadkit.contracts.data.sql.database import DatabaseProviderProtocol

_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

__all__ = ["DatabaseContentCheckpointStore"]


def _entry_to_json(entry: ContentCheckpointEntry) -> str:
    d = asdict(entry)
    d["completed_at"] = entry.completed_at.isoformat()
    payload = dumps(d)
    return payload.decode() if isinstance(payload, bytes) else payload


def _entry_from_json(data: dict[str, Any]) -> ContentCheckpointEntry:
    data = dict(data)
    data["completed_at"] = datetime.fromisoformat(data["completed_at"])
    return ContentCheckpointEntry(**data)


class DatabaseContentCheckpointStore:
    """Content-addressed checkpoint store backed by a SQL database.

    Creates a ``workflow_content_checkpoints_v2`` table with columns
    ``key_str`` (PK), ``entry_json``, ``stage_handler_version``,
    ``output_size_bytes``, ``completed_at``, and ``created_at``.
    """

    def __init__(
        self,
        provider: DatabaseProviderProtocol,
        table_name: str = "workflow_content_checkpoints_v2",
    ) -> None:
        if not _TABLE_NAME_RE.fullmatch(table_name):
            raise ValueError("Invalid table name.")
        self._provider = provider
        self._table_name = table_name
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()

    def _sql(self, sql: str) -> str:
        """Translate ``?`` placeholders to the provider dialect style."""
        dialect = str(getattr(self._provider, "name", "sqlite"))
        return translate_placeholders(sql, dialect)

    async def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._schema_lock:
            # Re-check under the lock: another coroutine may have completed
            # the DDL between the first check and the lock acquisition.
            if not self._schema_ready:
                result = await self._provider.execute(
                    f"CREATE TABLE IF NOT EXISTS {self._table_name} ("
                    "key_str TEXT PRIMARY KEY,"
                    "entry_json TEXT NOT NULL,"
                    "stage_handler_version TEXT NOT NULL,"
                    "output_size_bytes INTEGER NOT NULL,"
                    "completed_at TEXT NOT NULL,"
                    "created_at DOUBLE PRECISION NOT NULL"
                    ")"
                )
                if not isinstance(result, QueryResult) or result.success is not True:
                    raise RuntimeError("Could not initialize content checkpoints")
                self._schema_ready = True

    async def get(self, key: ContentCheckpointKey) -> ContentCheckpointEntry | None:
        await self._ensure_schema()
        result = await self._provider.execute_query(
            self._sql(  # noqa: S608 -- table name allowlisted by _TABLE_NAME_RE in __init__
                f"SELECT key_str, entry_json FROM {self._table_name} WHERE key_str = ?"
            ),
            [key.as_str()],
        )
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or not isinstance(result.rows, list)
            or type(result.row_count) is not int
            or result.row_count != len(result.rows)
            or len(result.rows) > 1
        ):
            raise RuntimeError("Could not read content checkpoint")
        if not result.rows:
            return None
        row = result.rows[0]
        if not isinstance(row, dict) or row.get("key_str") != key.as_str():
            raise RuntimeError("Invalid content checkpoint identity")
        try:
            raw = row["entry_json"]
            if not isinstance(raw, (str, bytes)):
                raise TypeError("invalid checkpoint encoding")
            data = loads(raw)
            if not isinstance(data, dict):
                raise TypeError("invalid checkpoint data")
            entry = _entry_from_json(data)
            if (
                not isinstance(entry.stage_handler_version, str)
                or type(entry.output_size_bytes) is not int
                or entry.output_size_bytes < 0
                or not isinstance(entry.metadata, dict)
                or not isinstance(entry.output_blob_ref, (str, type(None)))
            ):
                raise TypeError("invalid checkpoint fields")
            return entry
        except Exception:  # noqa: BLE001 — malformed stored content can contain private data
            raise RuntimeError("Invalid content checkpoint entry") from None

    async def set(
        self, key: ContentCheckpointKey, entry: ContentCheckpointEntry
    ) -> None:
        """Set a checkpoint entry, using ON CONFLICT DO NOTHING for safety.

        A zero-row result is accepted for an existing key, but can also mean
        that a database trigger suppressed the insertion. Outcomes after errors
        or cancellation may be unknown; do not assume outputs are identical.
        """
        await self._ensure_schema()
        entry_json = _entry_to_json(entry)
        now_ts = time.time()
        result = await self._provider.execute(
            self._sql(  # noqa: S608 -- table name allowlisted by _TABLE_NAME_RE in __init__
                f"INSERT INTO {self._table_name} "
                f"(key_str, entry_json, stage_handler_version, "
                f"output_size_bytes, completed_at, created_at) "
                f"VALUES (?, ?, ?, ?, ?, ?) "
                f"ON CONFLICT (key_str) DO NOTHING"
            ),
            [
                key.as_str(),
                entry_json,
                entry.stage_handler_version,
                entry.output_size_bytes,
                entry.completed_at.isoformat(),
                now_ts,
            ],
        )
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or type(result.row_count) is not int
            or result.row_count not in (0, 1)
        ):
            raise RuntimeError("Could not write content checkpoint")

    async def evict(self, key: ContentCheckpointKey) -> None:
        await self._ensure_schema()
        result = await self._provider.execute_delete(
            self._table_name,
            self._sql("key_str = ?"),
            [key.as_str()],
        )
        if (
            not isinstance(result, DeleteResult)
            or result.success is not True
            or type(result.affected_rows) is not int
            or result.affected_rows not in (0, 1)
        ):
            raise RuntimeError("Could not evict content checkpoint")

    async def list_by_stage(
        self,
        stage_id: str,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> Sequence[ContentCheckpointKey]:
        if type(limit) is not int or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        prefix = ContentCheckpointKey.listing_prefix(stage_id, tenant_id)
        if limit == 0:
            return []
        await self._ensure_schema()
        result = await self._provider.execute_query(
            self._sql(  # noqa: S608 -- table name allowlisted by _TABLE_NAME_RE in __init__
                f"SELECT key_str FROM {self._table_name} WHERE key_str LIKE ? LIMIT ?"
            ),
            [prefix + "%", limit],
        )
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or not isinstance(result.rows, list)
            or type(result.row_count) is not int
            or result.row_count != len(result.rows)
            or len(result.rows) > limit
        ):
            raise RuntimeError("Could not list content checkpoints")
        keys: list[ContentCheckpointKey] = []
        try:
            for row in result.rows:
                raw = row["key_str"]
                key = ContentCheckpointKey.from_str(raw)
                if key.stage_id != stage_id or (
                    tenant_id is not None and key.tenant_id != tenant_id
                ):
                    raise ValueError("checkpoint outside requested scope")
                if key in keys:
                    raise ValueError("duplicate checkpoint key")
                keys.append(key)
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("Invalid content checkpoint listing") from None
        return keys
