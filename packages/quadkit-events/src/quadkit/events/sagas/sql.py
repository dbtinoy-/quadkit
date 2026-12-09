"""SQLite/PostgreSQL saga records using explicit database acknowledgements."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from quadkit.contracts.data import DatabaseProviderProtocol
from quadkit.contracts.data.sql.database import QueryResult, provider_dialect
from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.store import (
    SagaStore,
    _checkpoint_pair,
    _interrupted_snapshot_key,
    _pristine_pending,
    _valid_provenance,
    _valid_version,
)
from quadkit.events.sagas.types import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
)
from quadkit.primitives import clock
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads

__all__ = ["SqlSagaStore"]

_DDL = """
CREATE TABLE IF NOT EXISTS saga_records (
    saga_id       VARCHAR(255) PRIMARY KEY,
    saga_name     VARCHAR(255) NOT NULL,
    status        VARCHAR(50)  NOT NULL DEFAULT 'pending',
    data          TEXT         NOT NULL DEFAULT '{}',
    steps         TEXT         NOT NULL DEFAULT '{}',
    created_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at  TIMESTAMP,
    error         TEXT,
    runner_kind   VARCHAR(16),
    definition_version VARCHAR(128)
);
CREATE INDEX IF NOT EXISTS idx_saga_name ON saga_records(saga_name);
CREATE INDEX IF NOT EXISTS idx_saga_status ON saga_records(status)
"""
_INSERT = (
    "INSERT INTO saga_records (saga_id, saga_name, status, data, steps, "
    "created_at, updated_at, completed_at, error, runner_kind, definition_version) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_UPSERT = _INSERT + (
    " ON CONFLICT (saga_id) DO UPDATE SET saga_name=excluded.saga_name, "
    "status=excluded.status, data=excluded.data, steps=excluded.steps, "
    "updated_at=excluded.updated_at, completed_at=excluded.completed_at, error=excluded.error, "
    "runner_kind=excluded.runner_kind, definition_version=excluded.definition_version"
)


def _step_to_dict(step: SagaStepRecord) -> dict[str, Any]:
    result = {
        "step_name": step.step_name,
        "status": step.status.value,
        "started_at": step.started_at.isoformat() if step.started_at else None,
        "completed_at": step.completed_at.isoformat() if step.completed_at else None,
        "output": step.output,
        "error": step.error,
        "attempts": step.attempts,
    }
    # Preserve canonical JSON for legacy records without this optional label.
    if step.reconciliation_id is not None:
        result["reconciliation_id"] = step.reconciliation_id
    if step.compensation_reconciliation_id is not None:
        result["compensation_reconciliation_id"] = step.compensation_reconciliation_id
    return result


def _naive_utc(dt: datetime | None) -> datetime | None:
    """Normalize to a naive UTC datetime for TIMESTAMP columns."""
    if dt is None:
        return None
    return dt if dt.tzinfo is None else dt.astimezone(UTC).replace(tzinfo=None)


def _dict_to_step(d: dict[str, Any]) -> SagaStepRecord:
    def _dt(val: Any) -> datetime | None:
        if val is None:
            return None
        return val if isinstance(val, datetime) else datetime.fromisoformat(val)

    if (
        not isinstance(d, dict)
        or not isinstance(d.get("step_name"), str)
        or not d["step_name"].strip()
        or not isinstance(d.get("output", {}), dict)
        or type(d.get("attempts", 0)) is not int
        or d.get("attempts", 0) < 0
        or not isinstance(d.get("error"), (str, type(None)))
        or not _valid_version(d.get("reconciliation_id"))
        or not _valid_version(d.get("compensation_reconciliation_id"))
    ):
        raise ValueError("Invalid saga step")
    return SagaStepRecord(
        step_name=d["step_name"],
        status=SagaStepStatus(d["status"]),
        started_at=_dt(d.get("started_at")),
        completed_at=_dt(d.get("completed_at")),
        output=d.get("output", {}),
        error=d.get("error"),
        attempts=d.get("attempts", 0),
        reconciliation_id=d.get("reconciliation_id"),
        compensation_reconciliation_id=d.get("compensation_reconciliation_id"),
    )


def _rows(result: Any) -> list[dict[str, Any]]:
    if (
        not isinstance(result, QueryResult)
        or result.success is not True
        or not isinstance(result.rows, list)
        or type(result.row_count) is not int
        or result.row_count != len(result.rows)
        or any(not isinstance(row, dict) for row in result.rows)
    ):
        raise EventStoreError("Invalid saga database read result")
    return result.rows


def _write_count(result: Any, allowed: tuple[int, ...]) -> int:
    if (
        not isinstance(result, QueryResult)
        or result.success is not True
        or not isinstance(result.rows, list)
        or result.rows
        or type(result.row_count) is not int
        or result.row_count not in allowed
    ):
        raise EventStoreError("Invalid saga database write acknowledgement")
    return result.row_count


def _record_params(record: SagaRecord, now: datetime) -> list[Any]:
    try:
        snapshot = deepcopy(record)
        if (
            not isinstance(snapshot, SagaRecord)
            or not isinstance(snapshot.saga_id, str)
            or not snapshot.saga_id.strip()
            or len(snapshot.saga_id) > 255
            or not isinstance(snapshot.saga_name, str)
            or not snapshot.saga_name.strip()
            or len(snapshot.saga_name) > 255
            or not isinstance(snapshot.status, SagaStatus)
            or not _valid_provenance(snapshot)
            or not isinstance(snapshot.data, dict)
            or not isinstance(snapshot.steps, dict)
            or not isinstance(snapshot.error, (str, type(None)))
            or not isinstance(snapshot.created_at, datetime)
            or (
                snapshot.completed_at is not None
                and not isinstance(snapshot.completed_at, datetime)
            )
        ):
            raise ValueError("Invalid saga record")
        step_values = {}
        for name, step in snapshot.steps.items():
            if (
                not isinstance(name, str)
                or not isinstance(step, SagaStepRecord)
                or step.step_name != name
            ):
                raise ValueError("Invalid saga step")
            encoded = _step_to_dict(step)
            _dict_to_step(encoded)
            step_values[name] = encoded
        return [
            snapshot.saga_id,
            snapshot.saga_name,
            snapshot.status.value,
            strict_json_dumps(snapshot.data),
            strict_json_dumps(step_values),
            _naive_utc(snapshot.created_at),
            _naive_utc(now),
            _naive_utc(snapshot.completed_at),
            snapshot.error,
            snapshot.runner_kind,
            snapshot.definition_version,
        ]
    except Exception:  # noqa: BLE001 — payloads and copy/serialization errors may be private
        raise EventStoreError("Could not encode saga record") from None


def _provenance_predicate(record: SagaRecord) -> tuple[str, list[str]]:
    clauses = []
    values = []
    for column, value in (
        ("runner_kind", record.runner_kind),
        ("definition_version", record.definition_version),
    ):
        if value is None:
            clauses.append(column + " IS NULL")
        else:
            clauses.append(column + " = ?")
            values.append(value)
    return " AND ".join(clauses), values


class SqlSagaStore(SagaStore):
    """SQLite/PostgreSQL saga storage; writes are not execution fencing."""

    def __init__(self, db: DatabaseProviderProtocol) -> None:
        self._db = db

    def _sql(self, sql: str) -> str:
        dialect = provider_dialect(self._db)
        if dialect == "sqlite":
            return sql
        if dialect in ("postgres", "postgresql"):
            parts = sql.split(
                "?"
            )  # All statements here are static, with no quoted '?'.
            return "".join(
                part + (f"${i + 1}" if i < len(parts) - 1 else "")
                for i, part in enumerate(parts)
            )
        raise EventStoreError("Unsupported saga database dialect")

    async def initialize(self) -> None:
        """Create the saga table and indexes, checking each response."""
        for stmt in _DDL.split(";"):
            if stmt.strip():
                result = await self._db.execute(self._sql(stmt.strip()), [])
                if not isinstance(result, QueryResult) or result.success is not True:
                    raise EventStoreError("Could not initialize saga database")
        # CREATE TABLE IF NOT EXISTS does not upgrade an existing legacy table.
        # Inspect rather than probing nonexistent columns with a failing query.
        try:
            dialect = provider_dialect(self._db)
            if dialect == "sqlite":
                query = "PRAGMA table_info(saga_records)"
            else:
                query = (
                    "SELECT attname AS name FROM pg_catalog.pg_attribute "
                    "WHERE attrelid = 'saga_records'::regclass "
                    "AND attnum > 0 AND NOT attisdropped"
                )
            columns = _rows(await self._db.execute_query(query, []))
            names = [row.get("name") for row in columns]
            if (
                any(type(name) is not str for name in names)
                or len(set(names)) != len(names)
                or not {"runner_kind", "definition_version"}.issubset(names)
            ):
                raise EventStoreError("Saga schema requires provenance migration")
        except EventStoreError:
            raise
        except Exception:  # noqa: BLE001 — provider failures may contain private details
            raise EventStoreError("Could not verify saga schema") from None

    async def create(self, record: SagaRecord) -> bool:
        """Insert only if absent; False means an existing ID was not replaced."""
        now = clock.now()
        params = _record_params(record, now)
        result = await self._db.execute(
            self._sql(_INSERT + " ON CONFLICT (saga_id) DO NOTHING"), params
        )
        created = _write_count(result, (0, 1)) == 1
        if created:
            record.updated_at = now
        return created

    async def claim_pending(self, expected: SagaRecord) -> bool:
        """Compare a pending snapshot and durably mark it running in one update."""
        if not _pristine_pending(expected):
            raise EventStoreError("Invalid pending saga snapshot")
        try:
            # The manager must never run actions inside an uncommitted claim.
            manager = getattr(self._db, "transaction_manager", None)
            if manager is None or manager.in_transaction is not False:
                raise EventStoreError("Saga claim requires an idle transaction manager")
            snapshot = deepcopy(expected)
            params = _record_params(snapshot, clock.now())
            provenance, provenance_values = _provenance_predicate(snapshot)
            result = await self._db.execute(
                self._sql(
                    "UPDATE saga_records SET status = 'running', updated_at = ? "
                    "WHERE saga_id = ? AND saga_name = ? AND status = 'pending' "
                    "AND data = ? AND steps = ? AND created_at = ? AND updated_at = ? "
                    "AND completed_at IS NULL AND error IS NULL AND " + provenance
                ),
                [
                    params[6],
                    params[0],
                    params[1],
                    params[3],
                    params[4],
                    params[5],
                    _naive_utc(snapshot.updated_at),
                    *provenance_values,
                ],
            )
            return _write_count(result, (0, 1)) == 1
        except EventStoreError:
            raise
        except Exception:  # noqa: BLE001 — database and copy errors can be sensitive
            raise EventStoreError(
                "Could not claim pending saga; outcome unknown"
            ) from None

    async def save_checkpoint(self, expected: SagaRecord, updated: SagaRecord) -> bool:
        """Compare a full active snapshot and atomically save the next checkpoint."""
        try:
            manager = getattr(self._db, "transaction_manager", None)
            if manager is None or manager.in_transaction is not False:
                raise EventStoreError(
                    "Saga checkpoint requires an idle transaction manager"
                )
            prior, following = deepcopy(expected), deepcopy(updated)
            _checkpoint_pair(prior, following)
            old = _record_params(prior, prior.updated_at)
            new = _record_params(following, following.updated_at)
            error_clause = "error IS NULL" if prior.error is None else "error = ?"
            provenance, provenance_values = _provenance_predicate(prior)
            values = [
                new[2],
                new[3],
                new[4],
                new[6],
                new[7],
                new[8],
                old[0],
                old[1],
                old[2],
                old[3],
                old[4],
                old[5],
                old[6],
            ]
            if prior.error is not None:
                values.append(prior.error)
            values.extend(provenance_values)
            result = await self._db.execute(
                self._sql(
                    "UPDATE saga_records SET status = ?, data = ?, steps = ?, "
                    "updated_at = ?, completed_at = ?, error = ? "
                    "WHERE saga_id = ? AND saga_name = ? AND status = ? "
                    "AND data = ? AND steps = ? AND created_at = ? AND updated_at = ? "
                    "AND completed_at IS NULL AND "
                    + error_clause
                    + " AND "
                    + provenance
                ),
                values,
            )
            return _write_count(result, (0, 1)) == 1
        except EventStoreError:
            raise
        except Exception:  # noqa: BLE001 — errors may contain data or follow a commit
            raise EventStoreError(
                "Could not save saga checkpoint; outcome unknown"
            ) from None

    async def mark_interrupted_failed(self, expected: SagaRecord) -> bool:
        """Compare the full snapshot and atomically mark it failed; do not replay."""
        try:
            manager = getattr(self._db, "transaction_manager", None)
            if manager is None or manager.in_transaction is not False:
                raise EventStoreError(
                    "Saga abandonment requires an idle transaction manager"
                )
            snapshot = deepcopy(expected)
            _interrupted_snapshot_key(snapshot)
            now = clock.now()
            params = _record_params(snapshot, now)
            error_clause = "error IS NULL" if snapshot.error is None else "error = ?"
            provenance, provenance_values = _provenance_predicate(snapshot)
            values = [
                params[6],
                params[6],
                params[0],
                params[1],
                params[2],
                params[3],
                params[4],
                params[5],
                _naive_utc(snapshot.updated_at),
            ]
            if snapshot.error is not None:
                values.append(snapshot.error)
            values.extend(provenance_values)
            result = await self._db.execute(
                self._sql(
                    "UPDATE saga_records SET status = 'failed', updated_at = ?, completed_at = ? "
                    "WHERE saga_id = ? AND saga_name = ? AND status = ? "
                    "AND data = ? AND steps = ? AND created_at = ? AND updated_at = ? "
                    "AND completed_at IS NULL AND "
                    + error_clause
                    + " AND "
                    + provenance
                ),
                values,
            )
            return _write_count(result, (0, 1)) == 1
        except EventStoreError:
            raise
        except Exception:  # noqa: BLE001 — errors may contain data or follow a commit
            raise EventStoreError("Could not abandon saga; outcome unknown") from None

    async def save(self, record: SagaRecord) -> None:
        """Upsert one record; concurrent writers remain last-writer-wins."""
        now = clock.now()
        params = _record_params(record, now)
        result = await self._db.execute(self._sql(_UPSERT), params)
        _write_count(result, (1,))
        record.updated_at = now

    async def load(self, saga_id: str) -> SagaRecord | None:
        rows = _rows(
            await self._db.execute_query(
                self._sql("SELECT * FROM saga_records WHERE saga_id = ? LIMIT 1"),
                [saga_id],
            )
        )
        if len(rows) > 1:
            raise EventStoreError("Invalid saga database read result")
        if not rows:
            return None
        record = self._row_to_record(rows[0])
        if record.saga_id != saga_id:
            raise EventStoreError("Invalid saga database record")
        return record

    async def list_by_name(self, saga_name: str) -> list[SagaRecord]:
        rows = _rows(
            await self._db.execute_query(
                self._sql(
                    "SELECT * FROM saga_records WHERE saga_name = ? ORDER BY created_at DESC"
                ),
                [saga_name],
            )
        )
        records = [self._row_to_record(row) for row in rows]
        if any(record.saga_name != saga_name for record in records):
            raise EventStoreError("Invalid saga database record")
        return records

    async def delete(self, saga_id: str) -> bool:
        result = await self._db.execute(
            self._sql("DELETE FROM saga_records WHERE saga_id = ?"), [saga_id]
        )
        return _write_count(result, (0, 1)) == 1

    def _row_to_record(self, row: dict[str, Any]) -> SagaRecord:
        try:
            raw_steps = strict_json_loads(row["steps"])
            data = strict_json_loads(row["data"])
            if not isinstance(raw_steps, dict) or not isinstance(data, dict):
                raise TypeError("Invalid saga payload")
            steps = {name: _dict_to_step(value) for name, value in raw_steps.items()}
            if any(
                not isinstance(name, str) or name != step.step_name
                for name, step in steps.items()
            ):
                raise ValueError("Invalid saga step identity")

            def _dt(value: Any) -> datetime:
                return (
                    value
                    if isinstance(value, datetime)
                    else datetime.fromisoformat(value)
                )

            record = SagaRecord(
                saga_id=row["saga_id"],
                saga_name=row["saga_name"],
                status=SagaStatus(row["status"]),
                data=data,
                steps=steps,
                created_at=_dt(row["created_at"]),
                updated_at=_dt(row["updated_at"]),
                completed_at=None
                if row.get("completed_at") is None
                else _dt(row["completed_at"]),
                error=row.get("error"),
                runner_kind=row["runner_kind"],
                definition_version=row["definition_version"],
            )
            if (
                not _valid_provenance(record)
                or not isinstance(record.saga_id, str)
                or not record.saga_id.strip()
                or not isinstance(record.saga_name, str)
                or not record.saga_name.strip()
                or not isinstance(record.error, (str, type(None)))
            ):
                raise ValueError("Invalid saga fields")
            return record
        except Exception:  # noqa: BLE001 — corrupt database rows may contain private data
            raise EventStoreError("Invalid saga database record") from None
