"""PostgreSQL Snapshot Store Implementation."""

from __future__ import annotations

from datetime import UTC, datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any

from quadkit.contracts.data.identifiers import Table
from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores._write_ack import require_single_insert
from quadkit.events.stores.base import AbstractSnapshotStore
from quadkit.events.stores.postgres.queries import PostgresQueries
from quadkit.events.types import Snapshot
from quadkit.logging import get_logger
from quadkit.serialization import dumps, loads

if TYPE_CHECKING:
    from uuid import UUID

    from quadkit.contracts.data.sql.database import DatabaseProviderProtocol
    from quadkit.events.stores.postgres.config import PostgresEventStoreConfig

logger = get_logger(__name__)


class PostgresSnapshotStore(AbstractSnapshotStore):
    """PostgreSQL snapshot store implementation.

    This store manages aggregate snapshots for optimized loading.
    Standardized to Snapshot objects (M-14).
    """

    def __init__(
        self,
        config: PostgresEventStoreConfig,
        provider: DatabaseProviderProtocol,
    ) -> None:
        """Initialize PostgreSQL snapshot store.

        Args:
            config: PostgreSQL configuration (for table names).
            provider: The generic database provider injected via DI.
        """
        self.config = config
        self.provider = provider
        table = Table(self.config.snapshots_table)
        self._table = str(table)
        self._table_name = table.name
        self._connected = False

    async def connect(self) -> None:
        """Connection managed by provider."""
        self._connected = True

    async def save_snapshot(self, snapshot: Snapshot) -> None:
        """Save a snapshot (M-14 standardized API)."""
        if snapshot.metadata:
            raise EventStoreError("PostgreSQL snapshot metadata is not supported")
        if type(snapshot.version) is not int or snapshot.version < 0:
            raise ValueError("snapshot version must be a non-negative integer")
        if not isinstance(snapshot.state, dict):
            raise TypeError("snapshot state must be a dictionary")
        async with self.provider.transaction():
            result = await self.provider.execute(
                PostgresQueries.INSERT_SNAPSHOT.format(table=self._table),
                [
                    str(snapshot.aggregate_id),
                    snapshot.aggregate_type,
                    snapshot.version,
                    dumps(snapshot.state),
                    snapshot.timestamp or datetime.now(UTC),
                ],
            )
            require_single_insert(result, "Could not save PostgreSQL snapshot")

    async def get_latest(self, aggregate_id: str) -> Snapshot | None:
        """Get the latest snapshot (M-14 standardized API)."""
        result = await self.provider.execute_query(
            PostgresQueries.GET_LATEST_SNAPSHOT.format(table=self._table),
            [str(aggregate_id)],
        )
        return self._read_result(result, str(aggregate_id))

    async def get_by_version(
        self,
        aggregate_id: str | UUID,
        version: int,
    ) -> Snapshot | None:
        """Get a specific snapshot version."""
        if type(version) is not int or version < 0:
            raise ValueError("snapshot version must be a non-negative integer")
        result = await self.provider.execute_query(
            PostgresQueries.GET_SNAPSHOT_BY_VERSION.format(table=self._table),
            [str(aggregate_id), version],
        )
        return self._read_result(result, str(aggregate_id), version)

    async def delete(self, aggregate_id: str | UUID) -> None:
        """Delete all snapshots for an aggregate."""
        async with self.provider.transaction():
            result = await self.provider.execute_delete(
                self._table_name,
                "aggregate_id = $1",
                [str(aggregate_id)],
            )
            if (
                not isinstance(result, DeleteResult)
                or result.success is not True
                or type(result.affected_rows) is not int
                or result.affected_rows < 0
            ):
                raise EventStoreError("Could not delete PostgreSQL snapshots")

    async def delete_old_snapshots(
        self, aggregate_id: str | UUID, keep_count: int = 3
    ) -> int:
        """Delete older retained snapshots and return the acknowledged count.

        Concurrent writers and delete-suppressing triggers can affect retention;
        this operation does not fence writes or verify which rows remain.
        """
        if type(keep_count) is not int or keep_count < 0:
            raise ValueError("keep_count must be a non-negative integer")
        where = (
            "aggregate_id = $1 AND version NOT IN ("
            f"SELECT version FROM {self._table} WHERE aggregate_id = $1 "
            "ORDER BY version DESC LIMIT $2)"
        )
        async with self.provider.transaction():
            result = await self.provider.execute_delete(
                self._table_name, where, [str(aggregate_id), keep_count]
            )
            if (
                not isinstance(result, DeleteResult)
                or result.success is not True
                or type(result.affected_rows) is not int
                or result.affected_rows < 0
            ):
                raise EventStoreError("Could not delete PostgreSQL snapshots")
            return result.affected_rows

    async def close(self) -> None:
        """Cleanup resources."""
        self._connected = False

    def _read_result(
        self, result: Any, aggregate_id: str, version: int | None = None
    ) -> Snapshot | None:
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or not isinstance(result.rows, list)
            or type(result.row_count) is not int
            or result.row_count != len(result.rows)
            or len(result.rows) > 1
        ):
            raise EventStoreError("Could not read PostgreSQL snapshot")
        if not result.rows:
            return None
        try:
            row = result.rows[0]
            if not isinstance(row, dict) or str(row["aggregate_id"]) != aggregate_id:
                raise ValueError("invalid snapshot identity")
            if not isinstance(row["aggregate_type"], str):
                raise TypeError("invalid snapshot type")
            row_version = row["version"]
            if type(row_version) is not int or row_version < 0:
                raise ValueError("invalid snapshot version")
            if version is not None and row_version != version:
                raise ValueError("wrong snapshot version")
            state = loads(row["state"])
            if not isinstance(state, dict):
                raise TypeError("invalid snapshot state")
            timestamp = row["timestamp"]
            if isinstance(timestamp, str):
                timestamp = datetime.fromisoformat(timestamp)
            if not isinstance(timestamp, datetime):
                raise TypeError("invalid snapshot timestamp")
            return Snapshot(
                aggregate_id=row["aggregate_id"],
                aggregate_type=row["aggregate_type"],
                version=row_version,
                state=state,
                timestamp=timestamp,
            )
        except Exception:  # noqa: BLE001 — malformed rows may expose private state
            raise EventStoreError("Invalid PostgreSQL snapshot row") from None

    async def __aenter__(self) -> PostgresSnapshotStore:
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Async context manager exit."""
        await self.close()
