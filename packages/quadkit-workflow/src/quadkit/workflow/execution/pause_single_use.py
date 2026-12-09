"""Opt-in immutable SQL pause checkpoints with atomic one-time claims.

Claiming a checkpoint is not an effect fence or a durable execution log. See
``WorkflowEngine.resume_once`` and the workflow guide before using this store.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.serialization.strict_json import strict_json_loads
from quadkit.workflow.execution.pause_database import (
    DatabasePauseCheckpointStore,
    _id,
    _state_to_json,
)

if TYPE_CHECKING:
    from quadkit.contracts.data.sql.database import DatabaseProviderProtocol

__all__ = [
    "SingleUseDatabasePauseCheckpointStore",
    "SingleUsePauseInspection",
    "SingleUsePauseReference",
]


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _claim_id(value: object) -> str:
    if type(value) is not UUID or value.version != 4:
        raise ValueError("claim_id must be a UUID version 4")
    return str(value)


def _rows(result: object, *, maximum: int = 1) -> list[dict[str, Any]]:
    if (
        not isinstance(result, QueryResult)
        or result.success is not True
        or type(result.rows) is not list
        or type(result.row_count) is not int
        or result.row_count != len(result.rows)
        or len(result.rows) > maximum
        or any(type(row) is not dict for row in result.rows)
    ):
        raise RuntimeError("Invalid pause checkpoint acknowledgement; outcome unknown")
    return result.rows


def _snapshot(raw: object) -> dict[str, Any]:
    try:
        if type(raw) is not str:
            raise ValueError("Invalid state encoding")
        value = strict_json_loads(raw)
        if type(value) is not dict:
            raise ValueError("Invalid state")
        return value
    except Exception:  # noqa: BLE001 — stored state can contain sensitive data
        raise RuntimeError("Invalid single-use pause checkpoint") from None


@dataclass(frozen=True)
class SingleUsePauseReference:
    """Checkpoint and claim IDs only; not evidence of workflow effects."""

    checkpoint_id: str
    claim_id: UUID | None


def _reference(row: dict[str, Any]) -> SingleUsePauseReference:
    if "checkpoint_id" not in row or "claim_id" not in row:
        raise ValueError("Invalid checkpoint reference")
    checkpoint_id = _id(row.get("checkpoint_id"))
    token = row.get("claim_id")
    if token is None:
        parsed = None
    else:
        if type(token) is not str:
            raise ValueError("Invalid checkpoint claim")
        parsed = UUID(token)
        if parsed.version != 4 or str(parsed) != token:
            raise ValueError("Invalid checkpoint claim")
    return SingleUsePauseReference(checkpoint_id, parsed)


@dataclass(frozen=True)
class SingleUsePauseInspection:
    """Persisted state and claim identity, for access-controlled reconciliation."""

    checkpoint_id: str
    claim_id: UUID | None
    state: dict[str, Any]


class SingleUseDatabasePauseCheckpointStore(DatabasePauseCheckpointStore):
    """Fresh SQL table with immutable snapshots and one atomic claim per ID.

    This store deliberately rejects normal ``load``/``resume`` and overwrite
    operations. Use ``resume_once`` and independently reconcile unknown or
    interrupted claims. Never reuse or manually delete checkpoint identifiers.
    """

    def __init__(
        self,
        provider: DatabaseProviderProtocol,
        table_name: str = "workflow_single_use_pauses",
        *,
        create_if_missing: bool = True,
    ) -> None:
        if type(table_name) is not str or len(table_name.encode("utf-8")) > 63:
            raise ValueError("Invalid table name.")
        if type(create_if_missing) is not bool:
            raise TypeError("create_if_missing must be a bool")
        super().__init__(provider, table_name)
        self._create_if_missing = create_if_missing

    def _require_idle(self) -> None:
        # A successful claim must not remain inside an ambient transaction that
        # could later roll back after the workflow has executed effects.
        #
        # This deliberately imports nothing from ``quadkit.sql``. That package is
        # not a declared dependency of ``quadkit-workflow``, so importing its
        # providers here would make an optional integration a hard one: a user
        # who installs this package alone would get ``ModuleNotFoundError`` the
        # first time a pause checkpoint was claimed. `lint_imports` also treats
        # extension packages as independent, and this import broke that contract.
        #
        # What the check actually needs is the *state* of the provider and its
        # connection, not the provider's class identity. A dedicated, pool-free
        # connection is exactly one whose managers report no pool and no
        # transaction, so the duck-typed probes below ask for that directly.
        # A provider that does not expose these attributes fails closed through
        # the ``except`` below, which is the same outcome the type test gave.
        provider = cast("Any", self._provider)
        try:
            manager = provider.transaction_manager
            connections = provider.connection_manager
            conn = connections._connection
            if (
                provider.connection_pool is not None
                or connections.connection_pool is not None
                or manager.in_transaction is not False
                or conn is None
            ):
                raise ValueError("Unsupported provider")
            # SQLite exposes ``in_transaction`` as an attribute; asyncpg exposes
            # ``is_in_transaction()``. Probing for the attribute instead of
            # importing either driver keeps this check free of a dependency the
            # package does not declare, and still fails closed on a connection
            # that offers neither.
            in_transaction = getattr(conn, "in_transaction", None)
            if in_transaction is not None:
                if in_transaction is not False:
                    raise ValueError("Connection is not idle")
                return
            is_in_transaction = getattr(conn, "is_in_transaction", None)
            if is_in_transaction is None or is_in_transaction() is not False:
                raise ValueError("Connection is not idle")
        except Exception:  # noqa: BLE001 — unsupported/unsafe driver state
            raise RuntimeError(
                "Single-use pause store requires a dedicated idle SQL provider"
            ) from None

    async def _ensure_schema(self) -> None:
        self._require_idle()
        if self._schema_ready:
            return
        async with self._schema_lock:
            if not self._schema_ready:
                try:
                    _raise_if_cancelling()
                    if self._create_if_missing:
                        result = await self._provider.execute(
                            f"CREATE TABLE IF NOT EXISTS {self._table_name} ("  # noqa: S608 — validated identifier
                            "checkpoint_id TEXT PRIMARY KEY, state_json TEXT NOT NULL, claim_id TEXT)"
                        )
                    else:
                        result = await self._provider.execute_query(
                            f"SELECT checkpoint_id, state_json, claim_id FROM {self._table_name} WHERE 1=0"  # noqa: S608 — validated identifier
                        )
                    _raise_if_cancelling()
                    self._require_idle()
                    if not self._create_if_missing and _rows(result) != []:
                        raise ValueError("Invalid schema probe acknowledgement")
                except Exception:  # noqa: BLE001 — SQL details may be sensitive
                    _raise_if_cancelling()
                    raise RuntimeError(
                        "Could not initialize single-use pause checkpoints"
                    ) from None
                if not isinstance(result, QueryResult) or result.success is not True:
                    raise RuntimeError(
                        "Could not initialize single-use pause checkpoints"
                    )
                self._schema_ready = True

    async def save(
        self, state: Mapping[str, Any], *, checkpoint_id: str | None = None
    ) -> str:
        """Insert an immutable snapshot; existing IDs are never overwritten."""
        resolved = _id(checkpoint_id) if checkpoint_id is not None else uuid4().hex
        body = _state_to_json(state)
        await self._ensure_schema()
        try:
            _raise_if_cancelling()
            result = await self._provider.execute(
                self._sql(
                    f"INSERT INTO {self._table_name} (checkpoint_id, state_json, claim_id) VALUES (?, ?, NULL) ON CONFLICT (checkpoint_id) DO NOTHING"
                ),  # noqa: S608
                [resolved, body],
            )
            _raise_if_cancelling()
            self._require_idle()
        except Exception:  # noqa: BLE001 — writes can commit before errors
            _raise_if_cancelling()
            raise RuntimeError(
                "Could not save single-use pause checkpoint; outcome unknown"
            ) from None
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or type(result.row_count) is not int
            or result.row_count != 1
        ):
            raise RuntimeError(
                "Could not save single-use pause checkpoint; outcome unknown"
            )
        return resolved

    async def load(self, checkpoint_id: str) -> dict[str, Any] | None:
        """Reject unclaimed resume; only ``resume_once`` may claim this store."""
        _id(checkpoint_id)
        raise RuntimeError("Use resume_once with single-use pause checkpoints")

    async def delete(self, checkpoint_id: str) -> bool:
        """Reject deletion because ID reuse would defeat the one-time claim."""
        _id(checkpoint_id)
        raise RuntimeError(
            "Single-use pause checkpoints cannot be deleted through this store"
        )

    async def claim_once(
        self,
        checkpoint_id: str,
        claim_id: UUID,
        *,
        expected: SingleUsePauseInspection | None = None,
    ) -> dict[str, Any] | None:
        """Claim once, optionally requiring exact stored bytes for an observation."""
        checkpoint_id, token = _id(checkpoint_id), _claim_id(claim_id)
        expected_json = None
        if expected is not None:
            if (
                type(expected) is not SingleUsePauseInspection
                or expected.checkpoint_id != checkpoint_id
                or expected.claim_id is not None
                or type(expected.state) is not dict
            ):
                raise ValueError("Expected an unclaimed checkpoint inspection")
            expected_json = _state_to_json(expected.state)
        await self._ensure_schema()
        try:
            _raise_if_cancelling()
            # SQLite's query path does not commit UPDATE ... RETURNING;
            # use the provider mutation path before inspecting the claimed row.
            query = f"UPDATE {self._table_name} SET claim_id = ? WHERE checkpoint_id = ? AND claim_id IS NULL"  # noqa: S608 — validated identifier
            params = [token, checkpoint_id]
            if expected_json is not None:
                if str(getattr(self._provider, "name", "sqlite")) == "postgres":
                    query += (
                        " AND convert_to(state_json, 'UTF8') = convert_to(?, 'UTF8')"
                    )
                else:
                    query += " AND CAST(state_json AS BLOB) = CAST(? AS BLOB)"
                params.append(expected_json)
            result = await self._provider.execute(self._sql(query), params)
            _raise_if_cancelling()
            self._require_idle()
            if (
                not isinstance(result, QueryResult)
                or result.success is not True
                or type(result.row_count) is not int
                or result.row_count not in (0, 1)
            ):
                raise ValueError("Invalid claim acknowledgement")
            if result.row_count == 0:
                return None
            inspection = await self.inspect(checkpoint_id)
            _raise_if_cancelling()
            if (
                inspection is None
                or inspection.claim_id != claim_id
                or (
                    expected_json is not None
                    and _state_to_json(inspection.state) != expected_json
                )
            ):
                raise ValueError("Invalid claim acknowledgement")
            return inspection.state
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — operation may already have committed
            _raise_if_cancelling()
            raise RuntimeError(
                "Could not claim pause checkpoint; outcome unknown"
            ) from None

    async def inspect(self, checkpoint_id: str) -> SingleUsePauseInspection | None:
        """Read persisted state and claim for operator reconciliation, not automatic replay."""
        checkpoint_id = _id(checkpoint_id)
        await self._ensure_schema()
        try:
            _raise_if_cancelling()
            result = await self._provider.execute_query(
                self._sql(
                    f"SELECT checkpoint_id, state_json, claim_id FROM {self._table_name} WHERE checkpoint_id = ?"
                ),  # noqa: S608
                [checkpoint_id],
            )
            _raise_if_cancelling()
            self._require_idle()
            rows = _rows(result)
            if not rows:
                return None
            row = rows[0]
            reference = _reference(row)
            if reference.checkpoint_id != checkpoint_id:
                raise ValueError("Invalid checkpoint identity")
            return SingleUsePauseInspection(
                checkpoint_id,
                reference.claim_id,
                deepcopy(_snapshot(row.get("state_json"))),
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — snapshots may contain private data
            _raise_if_cancelling()
            raise RuntimeError(
                "Could not inspect single-use pause checkpoint"
            ) from None

    async def list_checkpoints(
        self, *, after: str | None = None, limit: int = 100, claimed: bool | None = None
    ) -> list[SingleUsePauseReference]:
        """Page checkpoint and claim IDs for access-controlled reconciliation.

        Pass the last checkpoint ID as ``after`` for the next page. Pages are
        separate snapshots; concurrent changes can be missed or seen twice.
        This does not return state, release claims, or prove effects occurred.
        """
        if after is not None:
            after = _id(after)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if claimed is not None and type(claimed) is not bool:
            raise ValueError("claimed must be a boolean or None")
        await self._ensure_schema()
        clauses: list[str] = []
        values: list[Any] = []
        if after is not None:
            clauses.append("checkpoint_id > ?")
            values.append(after)
        if claimed is not None:
            clauses.append("claim_id IS NOT NULL" if claimed else "claim_id IS NULL")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        values.append(limit)
        try:
            _raise_if_cancelling()
            result = await self._provider.execute_query(
                self._sql(
                    f"SELECT checkpoint_id, claim_id FROM {self._table_name}{where} ORDER BY checkpoint_id LIMIT ?"
                ),  # noqa: S608 — validated identifier and fixed SQL clauses
                values,
            )
            _raise_if_cancelling()
            self._require_idle()
            references = [_reference(row) for row in _rows(result, maximum=limit)]
            ids = [item.checkpoint_id for item in references]
            if len(set(ids)) != len(ids) or any(
                claimed is not None and (item.claim_id is not None) != claimed
                for item in references
            ):
                raise ValueError("Invalid checkpoint inventory")
            return references
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — backend results may contain private data
            _raise_if_cancelling()
            raise RuntimeError("Could not list single-use pause checkpoints") from None
