"""Database-backed pause-state checkpoint store.

Persists paused workflow runs so a run survives a process restart.  Mirrors
:class:`~quadkit.workflow.checkpoint.store_database.DatabaseContentCheckpointStore`'s
use of ``DatabaseProviderProtocol`` — the provider owns the dialect, the store
owns its own table (``workflow_pause_checkpoints``), created on demand.

This is *not* the content-addressed cache: that store keys DAG stage outputs by
``(stage, tenant, input_hash, config_hash)`` and never holds a resumable run.

Example::

    from quadkit.workflow.execution.pause_database import DatabasePauseCheckpointStore

    store = DatabasePauseCheckpointStore(provider, table_name="workflow_checkpoints")
    engine = WorkflowEngine(..., checkpoint_store=store)
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import re
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.logging import get_logger
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads
from quadkit.workflow.dialect import translate_placeholders

if TYPE_CHECKING:
    from quadkit.contracts.data.sql.database import DatabaseProviderProtocol

logger = get_logger(__name__)

_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

DEFAULT_PAUSE_TABLE: str = "workflow_pause_checkpoints"

__all__ = ["DEFAULT_PAUSE_TABLE", "DatabasePauseCheckpointStore"]


def _state_to_json(state: Mapping[str, Any]) -> str:
    """Encode plain JSON, translating only engine-owned history tuple pairs."""
    try:
        data = dict(state)
        history = data.get("_history")
        if type(history) is list:
            data["_history"] = [
                list(item) if type(item) is tuple and len(item) == 2 else item
                for item in history
            ]
        return strict_json_dumps(data)
    except Exception:  # noqa: BLE001 — state and custom mapping can contain secrets
        raise ValueError(
            "Workflow checkpoint state must use strict JSON values."
        ) from None


def _id(value: object) -> str:
    if type(value) is not str or not value.strip() or len(value) > 512:
        raise ValueError(
            "checkpoint_id must be a nonempty string of at most 512 characters"
        )
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("checkpoint_id must be valid UTF-8") from None
    return value


class DatabasePauseCheckpointStore:
    """Pause-state checkpoint store backed by a SQL database.

    Creates a ``workflow_pause_checkpoints`` table with columns
    ``checkpoint_id`` (PK), ``definition_version``, ``state_json``,
    ``created_at`` and ``updated_at``.

    Args:
        provider: Database provider implementing ``DatabaseProviderProtocol``.
        table_name: Table used for pause checkpoints. Must be a plain
            identifier — the name is interpolated into DDL/DML.
    """

    def __init__(
        self,
        provider: DatabaseProviderProtocol,
        table_name: str = DEFAULT_PAUSE_TABLE,
    ) -> None:
        if type(table_name) is not str or not _TABLE_NAME_RE.fullmatch(table_name):
            raise ValueError("Invalid table name.")
        self._provider = provider
        self._table_name = table_name
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()

    @property
    def table_name(self) -> str:
        """SQL table holding the pause checkpoints."""
        return self._table_name

    def _sql(self, sql: str) -> str:
        """Translate ``?`` placeholders to the provider dialect style."""
        dialect = str(getattr(self._provider, "name", "sqlite"))
        return translate_placeholders(sql, dialect)

    async def _ensure_schema(self) -> None:
        """Create the checkpoint table on first use."""
        if self._schema_ready:
            return
        async with self._schema_lock:
            # Re-check under the lock: another coroutine may have completed
            # the DDL between the first check and the lock acquisition.
            if not self._schema_ready:
                try:
                    result = await self._provider.execute(
                        f"CREATE TABLE IF NOT EXISTS {self._table_name} ("
                        "checkpoint_id TEXT PRIMARY KEY,"
                        "definition_version INTEGER,"
                        "state_json TEXT NOT NULL,"
                        "created_at DOUBLE PRECISION NOT NULL,"
                        "updated_at DOUBLE PRECISION NOT NULL"
                        ")"
                    )
                except Exception:  # noqa: BLE001 — backend errors can contain private data
                    raise RuntimeError(
                        "Could not initialize pause checkpoints"
                    ) from None
                if not isinstance(result, QueryResult) or result.success is not True:
                    raise RuntimeError("Could not initialize pause checkpoints")
                self._schema_ready = True

    async def save(
        self,
        state: Mapping[str, Any],
        *,
        checkpoint_id: str | None = None,
    ) -> str:
        """Persist a paused run and return its checkpoint identifier.

        Args:
            state: Paused workflow state snapshot.
            checkpoint_id: Optional caller-chosen identifier; generated when
                omitted.

        Returns:
            The checkpoint identifier the state was stored under.
        """
        resolved_id = _id(checkpoint_id) if checkpoint_id is not None else uuid4().hex
        # Serialize before yielding so the statement and version use the same snapshot.
        state_json = _state_to_json(state)
        detached = strict_json_loads(state_json)
        version = detached.get("_definition_version")
        definition_version = version if type(version) is int else None
        now_ts = time.time()
        await self._ensure_schema()
        try:
            result = await self._provider.execute(
                self._sql(  # noqa: S608 -- table name allowlisted in __init__
                    f"INSERT INTO {self._table_name} "
                    "(checkpoint_id, definition_version, state_json, "
                    "created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (checkpoint_id) DO UPDATE SET "
                    "definition_version = excluded.definition_version, "
                    "state_json = excluded.state_json, "
                    "updated_at = excluded.updated_at"
                ),
                [resolved_id, definition_version, state_json, now_ts, now_ts],
            )
        except Exception:  # noqa: BLE001 — write may have committed and errors may contain data
            raise RuntimeError(
                "Could not write pause checkpoint; outcome unknown"
            ) from None
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or type(result.row_count) is not int
            or result.row_count != 1
        ):
            raise RuntimeError("Could not write pause checkpoint; outcome unknown")
        logger.debug("pause_checkpoint_saved")
        return resolved_id

    async def load(self, checkpoint_id: str) -> dict[str, Any] | None:
        """Load the paused state for *checkpoint_id*.

        Args:
            checkpoint_id: Identifier returned by :meth:`save`.

        Returns:
            The state snapshot, or ``None`` when the identifier is unknown.
            Corrupt records raise an error.
        """
        checkpoint_id = _id(checkpoint_id)
        await self._ensure_schema()
        try:
            result = await self._provider.execute_query(
                self._sql(  # noqa: S608 -- table name allowlisted in __init__
                    f"SELECT checkpoint_id, state_json FROM {self._table_name} WHERE checkpoint_id = ?"
                ),
                [checkpoint_id],
            )
        except Exception:  # noqa: BLE001 — backend may contain private data
            raise RuntimeError("Could not read pause checkpoint") from None
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or type(result.rows) is not list
            or type(result.row_count) is not int
            or result.row_count != len(result.rows)
            or len(result.rows) > 1
        ):
            raise RuntimeError("Could not read pause checkpoint")
        if not result.rows:
            logger.debug("pause_checkpoint_miss")
            return None
        try:
            row = result.rows[0]
            if type(row) is not dict or row.get("checkpoint_id") != checkpoint_id:
                raise ValueError("Invalid identity")
            raw = strict_json_loads(row["state_json"])
            if type(raw) is not dict:
                raise ValueError("Invalid state")
        except Exception:  # noqa: BLE001 — malformed data may contain secrets
            raise RuntimeError("Invalid pause checkpoint or identity") from None
        logger.debug("pause_checkpoint_loaded")
        return raw

    async def delete(self, checkpoint_id: str) -> bool:
        """Remove a paused run once it is resolved.

        Args:
            checkpoint_id: Identifier to remove.

        Returns:
            True if a row was removed, False if not found.
        """
        checkpoint_id = _id(checkpoint_id)
        await self._ensure_schema()
        try:
            result = await self._provider.execute_delete(
                self._table_name, self._sql("checkpoint_id = ?"), [checkpoint_id]
            )
        except Exception:  # noqa: BLE001 — delete may have committed
            raise RuntimeError(
                "Could not delete pause checkpoint; outcome unknown"
            ) from None
        if (
            not isinstance(result, DeleteResult)
            or result.success is not True
            or type(result.affected_rows) is not int
            or result.affected_rows not in (0, 1)
        ):
            raise RuntimeError("Could not delete pause checkpoint; outcome unknown")
        logger.debug("pause_checkpoint_deleted")
        return result.affected_rows == 1
