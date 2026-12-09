"""Opt-in PostgreSQL receipt lease queue, separate from TaskQueueProtocol.

Only queue state transitions are fenced. Handler effects are not transactional
with this queue and may outlive a lease. See the task guide for deployment and
reconciliation requirements.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast
from uuid import UUID

from quadkit.contracts.data.identifiers import Table
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES

__all__ = [
    "PostgresLeaseDelivery",
    "PostgresLeaseInspection",
    "PostgresLeaseQueue",
    "PostgresLeaseReference",
    "install_postgres_lease_queue",
]

# Same bound every other task backend uses. Kept as a local name so the
# existing call sites read unchanged.
_MAX_BODY = DEFAULT_MAX_PAYLOAD_BYTES
_MAX_GENERATION = 2**63 - 1


def _uuid(value: object, name: str, *, random: bool = False) -> UUID:
    if type(value) is not UUID or value.int == 0 or (random and value.version != 4):
        raise ValueError(
            f"{name} must be a nonzero UUID" + (" version 4" if random else "")
        )
    return value


def _stored_uuid(value: object, name: str, *, random: bool = False) -> UUID:
    if not isinstance(value, UUID):
        raise TypeError(f"Invalid stored {name}")
    return _uuid(UUID(str(value)), name, random=random)


def _duration(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 86_400_000:
        raise ValueError("lease_ms must be an integer between 1 and 86400000")
    return value


def _body(payload: object) -> str:
    try:
        if type(payload) is not dict:
            raise ValueError("payload must be an object")
        raw = strict_json_dumps(payload)
        if len(raw.encode("utf-8")) > _MAX_BODY:
            raise ValueError("payload is too large")
        return raw
    except Exception:  # noqa: BLE001 — payload may be private
        raise ValueError("Invalid or oversized task payload") from None


def _payload(raw: object) -> dict[str, Any]:
    if type(raw) is not str or len(raw.encode("utf-8")) > _MAX_BODY:
        raise ValueError("Invalid payload")
    result = strict_json_loads(raw)
    if type(result) is not dict:
        raise ValueError("Invalid payload")
    return result


def _cancel() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _idle(connection: Any) -> None:
    try:
        if connection.is_in_transaction() is not False:
            raise ValueError("not idle")
    except Exception:  # noqa: BLE001 — driver errors may include private details
        raise RuntimeError(
            "PostgreSQL lease queue requires a dedicated idle connection"
        ) from None


def _terminate(connection: Any) -> None:
    try:
        connection.terminate()
    except Exception:  # noqa: BLE001 — do not mask cancellation
        pass


def _tables(tasks_table: str, metadata_table: str) -> tuple[str, str]:
    tasks, metadata = Table(tasks_table), Table(metadata_table)
    if tasks.name == metadata.name:
        raise ValueError("task and metadata table names must be distinct")
    return str(tasks), str(metadata)


@dataclass(frozen=True)
class PostgresLeaseDelivery:
    """One lease incarnation. Its receipt does not fence handler effects."""

    queue_id: UUID
    task_id: UUID
    claim_id: UUID
    generation: int
    deadline: datetime
    payload: dict[str, Any]
    priority: int


@dataclass(frozen=True)
class PostgresLeaseInspection:
    """Point-in-time metadata, not evidence of handler execution or effects."""

    task_id: UUID
    state: Literal["pending", "leased", "expired", "completed"]
    claim_id: UUID | None
    generation: int
    deadline: datetime | None
    priority: int
    payload: dict[str, Any]


@dataclass(frozen=True)
class PostgresLeaseReference:
    """A point-in-time inventory reference, not an execution or effect record."""

    task_id: UUID
    state: Literal["pending", "leased", "expired", "completed"]
    generation: int
    deadline: datetime | None


def _reference(item: dict[str, Any]) -> PostgresLeaseReference:
    task_id = _stored_uuid(item.get("task_id"), "task_id", random=True)
    generation = item.get("generation")
    state = item.get("state")
    claim = item.get("claim_id")
    deadline = item.get("deadline")
    now = item.get("now")
    if (
        type(generation) is not int
        or not 0 <= generation <= _MAX_GENERATION
        or state not in ("pending", "leased", "completed")
        or not isinstance(now, datetime)
        or now.utcoffset() is None
    ):
        raise ValueError("Invalid task row")
    if state == "leased":
        claim = _stored_uuid(claim, "claim_id", random=True)
        if (
            generation < 1
            or not isinstance(deadline, datetime)
            or deadline.utcoffset() is None
        ):
            raise ValueError("Invalid task lease")
        if deadline <= now:
            state = "expired"
    elif (
        claim is not None
        or deadline is not None
        or (state == "completed" and generation < 1)
    ):
        raise ValueError("Invalid task state")
    return PostgresLeaseReference(
        task_id,
        cast("Literal['pending', 'leased', 'expired', 'completed']", state),
        generation,
        deadline,
    )


def _inspection(row: Any) -> PostgresLeaseInspection:
    item = dict(row)
    reference = _reference(item)
    priority = item.get("priority")
    if type(priority) is not int or not 0 <= priority <= 255:
        raise ValueError("Invalid task row")
    return PostgresLeaseInspection(
        reference.task_id,
        reference.state,
        (
            _stored_uuid(item.get("claim_id"), "claim_id", random=True)
            if reference.state in ("leased", "expired")
            else None
        ),
        reference.generation,
        reference.deadline,
        priority,
        _payload(item.get("payload")),
    )


async def install_postgres_lease_queue(
    connection: Any, *, tasks_table: str, metadata_table: str, queue_id: UUID
) -> None:
    """Provision fresh tables on a protected authoritative PostgreSQL primary.

    This is not migration or proof of physical identity, ACLs, durability or
    failover. The caller must independently fence old queues and reconcile work.
    """
    tasks, metadata = _tables(tasks_table, metadata_table)
    _uuid(queue_id, "queue_id")
    _idle(connection)
    try:
        _cancel()
        async with connection.transaction(isolation="read_committed"):
            _cancel()
            role = await connection.fetchrow(
                "SELECT pg_is_in_recovery() AS replica, current_setting('session_replication_role') AS role"
            )
            _cancel()
            if role is None or role["replica"] is not False or role["role"] != "origin":
                raise ValueError("Unsupported PostgreSQL session")
            status = await connection.execute(
                f"CREATE TABLE {tasks} (sequence BIGSERIAL UNIQUE NOT NULL, task_id UUID PRIMARY KEY, "  # noqa: S608 — validated identifier
                "payload TEXT NOT NULL, priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 255), "
                "state TEXT NOT NULL CHECK (state IN ('pending','leased','completed')), "
                "generation BIGINT NOT NULL CHECK (generation >= 0), claim_id UUID UNIQUE, deadline TIMESTAMPTZ, "
                "CHECK ((state='leased') = (claim_id IS NOT NULL AND deadline IS NOT NULL)), "
                "CHECK (state='leased' OR (claim_id IS NULL AND deadline IS NULL)))"
            )
            _cancel()
            if type(status) is not str or status != "CREATE TABLE":
                raise ValueError("Invalid table acknowledgement")
            status = await connection.execute(
                f"CREATE INDEX ON {tasks} (priority DESC, sequence ASC)"  # noqa: S608 — validated identifier
            )
            _cancel()
            if type(status) is not str or status != "CREATE INDEX":
                raise ValueError("Invalid index acknowledgement")
            status = await connection.execute(
                f"CREATE TABLE {metadata} (id SMALLINT PRIMARY KEY CHECK (id=1), queue_id UUID NOT NULL, "  # noqa: S608 — validated identifier
                "tasks_oid BIGINT NOT NULL, metadata_oid BIGINT NOT NULL)"
            )
            _cancel()
            if type(status) is not str or status != "CREATE TABLE":
                raise ValueError("Invalid table acknowledgement")
            inserted = await connection.fetchrow(
                f"INSERT INTO {metadata} (id,queue_id,tasks_oid,metadata_oid) "  # noqa: S608 — validated identifier
                "VALUES (1,$1,to_regclass($2)::oid::bigint,to_regclass($3)::oid::bigint) "
                "RETURNING queue_id, tasks_oid, metadata_oid",
                queue_id,
                tasks,
                metadata,
            )
            _cancel()
            if (
                inserted is None
                or inserted["queue_id"] != queue_id
                or any(
                    type(inserted[name]) is not int or inserted[name] <= 0
                    for name in ("tasks_oid", "metadata_oid")
                )
            ):
                raise ValueError("Invalid identity acknowledgement")
            for table in (tasks, metadata):
                status = await connection.execute(
                    f"REVOKE ALL ON TABLE {table} FROM PUBLIC"
                )  # noqa: S608
                _cancel()
                if type(status) is not str or status != "REVOKE":
                    raise ValueError("Invalid permissions acknowledgement")
            _cancel()
        _cancel()
    except asyncio.CancelledError:
        _terminate(connection)
        raise
    except Exception:  # noqa: BLE001 — DDL and driver errors can contain private data
        try:
            _cancel()
        except asyncio.CancelledError:
            _terminate(connection)
            raise
        raise RuntimeError(
            "Could not install PostgreSQL lease queue; outcome unknown"
        ) from None


class PostgresLeaseQueue:
    """Dedicated-connection queue with retained task IDs and fenced transitions.

    Calls on an instance are serialized. Use a separate dedicated connection and
    queue instance per concurrent actor; never share it with raw/ambient work.
    """

    def __init__(
        self, connection: Any, *, tasks_table: str, metadata_table: str, queue_id: UUID
    ) -> None:
        self._tasks, self._metadata = _tables(tasks_table, metadata_table)
        self._queue_id = _uuid(queue_id, "queue_id")
        self._connection = connection
        self._lock = asyncio.Lock()
        self._invalid = False

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        async with self._lock:
            if self._invalid:
                raise RuntimeError(
                    "PostgreSQL lease queue connection must be replaced after cancellation"
                )
            _idle(self._connection)
            try:
                _cancel()
                async with self._connection.transaction(isolation="read_committed"):
                    _cancel()
                    status = await self._connection.execute(
                        f"LOCK TABLE {self._tasks}, {self._metadata} IN ROW EXCLUSIVE MODE"  # noqa: S608 — validated identifiers
                    )
                    _cancel()
                    if type(status) is not str or status != "LOCK TABLE":
                        raise ValueError("Invalid lock acknowledgement")
                    await self._verify_identity()
                    _cancel()
                    yield
                    _cancel()
                _cancel()
            except asyncio.CancelledError:
                self._invalid = True
                _terminate(self._connection)
                raise
            except Exception:  # noqa: BLE001 — driver and stored values may be private
                try:
                    _cancel()
                except asyncio.CancelledError:
                    self._invalid = True
                    _terminate(self._connection)
                    raise
                raise RuntimeError(
                    "PostgreSQL lease queue operation failed; outcome unknown"
                ) from None

    async def _verify_identity(self) -> None:
        row = await self._connection.fetchrow(
            f"SELECT queue_id, tasks_oid, metadata_oid, to_regclass($1)::oid::bigint AS tasks, "  # noqa: S608
            "to_regclass($2)::oid::bigint AS metadata, pg_is_in_recovery() AS replica, "
            "current_setting('session_replication_role') AS role, current_schema() AS schema "
            f"FROM {self._metadata} WHERE id=1",
            self._tasks,
            self._metadata,
        )
        _cancel()
        if (
            row is None
            or row["queue_id"] != self._queue_id
            or row["replica"] is not False
            or row["role"] != "origin"
            or type(row["schema"]) is not str
            or any(
                type(row[name]) is not int or row[name] != row[f"{name}_oid"]
                for name in ("tasks", "metadata")
            )
            or row["tasks"] == row["metadata"]
        ):
            raise ValueError("Queue identity mismatch")
        relations = await self._connection.fetch(
            "SELECT c.oid::bigint AS oid, n.nspname AS schema, c.relkind::text AS kind, "
            "c.relpersistence::text AS persistence, c.relrowsecurity AS rls, c.relforcerowsecurity AS force_rls "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=ANY($1::oid[])",
            [row["tasks"], row["metadata"]],
        )
        _cancel()
        if (
            len(relations) != 2
            or {r["oid"] for r in relations} != {row["tasks"], row["metadata"]}
            or any(
                r["schema"] != row["schema"]
                or r["kind"] != "r"
                or r["persistence"] != "p"
                or r["rls"] is not False
                or r["force_rls"] is not False
                for r in relations
            )
        ):
            raise ValueError("Unsupported queue relations")

    async def enqueue(
        self, task_id: UUID, payload: dict[str, Any], *, priority: int = 0
    ) -> bool:
        """Insert a fresh UUID4 task or return false if the retained ID exists."""
        _uuid(task_id, "task_id", random=True)
        if type(priority) is not int or not 0 <= priority <= 255:
            raise ValueError("priority must be an integer from 0 to 255")
        body = _body(payload)
        async with self._transaction():
            row = await self._connection.fetchrow(
                f"INSERT INTO {self._tasks} (task_id,payload,priority,state,generation) "  # noqa: S608
                "VALUES ($1,$2,$3,'pending',0) ON CONFLICT (task_id) DO NOTHING RETURNING task_id",
                task_id,
                body,
                priority,
            )
            _cancel()
            if row is None:
                return False
            if row["task_id"] != task_id or not isinstance(row["task_id"], UUID):
                raise ValueError("Invalid enqueue acknowledgement")
            return True

    async def claim(
        self, claim_id: UUID, *, lease_ms: int
    ) -> PostgresLeaseDelivery | None:
        """Claim a pending or expired task; persist the fresh claim ID first."""
        _uuid(claim_id, "claim_id", random=True)
        duration = _duration(lease_ms)
        async with self._transaction():
            row = await self._connection.fetchrow(
                f"SELECT task_id,payload,priority,state,generation,claim_id,deadline,clock_timestamp() AS now FROM {self._tasks} "  # noqa: S608
                "WHERE state='pending' OR (state='leased' AND deadline <= clock_timestamp()) "
                "ORDER BY priority DESC, sequence ASC FOR UPDATE SKIP LOCKED LIMIT 1"
            )
            _cancel()
            if row is None:
                return None
            old = _inspection(row)
            if (
                old.state not in ("pending", "expired")
                or old.generation == _MAX_GENERATION
            ):
                raise ValueError("Invalid task candidate")
            updated = await self._connection.fetchrow(
                f"UPDATE {self._tasks} SET state='leased', claim_id=$2, generation=generation+1, "  # noqa: S608
                "deadline=clock_timestamp()+($3::bigint*interval '1 millisecond') WHERE task_id=$1 AND generation=$4 "
                "RETURNING task_id,payload,priority,state,generation,claim_id,deadline,clock_timestamp() AS now",
                old.task_id,
                claim_id,
                duration,
                old.generation,
            )
            _cancel()
            if updated is None:
                raise ValueError("Invalid claim acknowledgement")
            item = _inspection(updated)
            if (
                item.task_id != old.task_id
                or item.claim_id != claim_id
                or item.generation != old.generation + 1
                or item.state != "leased"
                or item.priority != old.priority
                or item.payload != old.payload
                or item.deadline is None
            ):
                raise ValueError("Invalid claim acknowledgement")
            return PostgresLeaseDelivery(
                self._queue_id,
                item.task_id,
                claim_id,
                item.generation,
                item.deadline,
                item.payload,
                item.priority,
            )

    def _delivery(self, delivery: object) -> PostgresLeaseDelivery:
        if (
            type(delivery) is not PostgresLeaseDelivery
            or delivery.queue_id != self._queue_id
        ):
            raise ValueError("delivery must belong to this queue")
        _uuid(delivery.task_id, "task_id", random=True)
        _uuid(delivery.claim_id, "claim_id", random=True)
        if (
            type(delivery.generation) is not int
            or not 1 <= delivery.generation <= _MAX_GENERATION
            or not isinstance(delivery.deadline, datetime)
            or delivery.deadline.utcoffset() is None
        ):
            raise ValueError("Invalid delivery")
        return delivery

    async def inspect(self, task_id: UUID) -> PostgresLeaseInspection | None:
        """Inspect current task metadata and payload for reconciliation."""
        _uuid(task_id, "task_id", random=True)
        async with self._transaction():
            row = await self._connection.fetchrow(
                f"SELECT task_id,payload,priority,state,generation,claim_id,deadline,clock_timestamp() AS now FROM {self._tasks} WHERE task_id=$1",  # noqa: S608
                task_id,
            )
            _cancel()
            if row is None:
                return None
            item = _inspection(row)
            if item.task_id != task_id:
                raise ValueError("Invalid task identity")
            return item

    async def inspect_claim(self, claim_id: UUID) -> PostgresLeaseInspection | None:
        """Find a retained lease by a previously persisted unique claim ID."""
        _uuid(claim_id, "claim_id", random=True)
        async with self._transaction():
            row = await self._connection.fetchrow(
                f"SELECT task_id,payload,priority,state,generation,claim_id,deadline,clock_timestamp() AS now FROM {self._tasks} WHERE claim_id=$1",  # noqa: S608
                claim_id,
            )
            _cancel()
            if row is None:
                return None
            item = _inspection(row)
            if item.claim_id != claim_id or item.state not in ("leased", "expired"):
                raise ValueError("Invalid claim identity")
            return item

    async def list_tasks(
        self, *, after: UUID | None = None, limit: int = 100
    ) -> tuple[PostgresLeaseReference, ...]:
        """List bounded references in UUID order; pages are independent snapshots.

        This is an operator inventory aid, not a complete live scan, queue order,
        effect history or settlement receipt. Protect access to task IDs.
        """
        if after is not None:
            _uuid(after, "after", random=True)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        async with self._transaction():
            rows = await self._connection.fetch(
                f"SELECT task_id,state,generation,claim_id,deadline,statement_timestamp() AS now FROM {self._tasks} "  # noqa: S608
                "WHERE ($1::uuid IS NULL OR task_id > $1) ORDER BY task_id LIMIT $2",
                after,
                limit,
            )
            _cancel()
            if len(rows) > limit:
                raise ValueError("Invalid inventory page")
            result = tuple(_reference(dict(row)) for row in rows)
            previous = after
            for reference in result:
                if previous is not None and reference.task_id.int <= previous.int:
                    raise ValueError("Invalid inventory order")
                previous = reference.task_id
            return result

    async def ack(self, delivery: PostgresLeaseDelivery) -> bool:
        """Retain a completed tombstone if the unexpired receipt still matches."""
        return await self._settle(delivery, "completed")

    async def release(self, delivery: PostgresLeaseDelivery) -> bool:
        """Requeue if the unexpired receipt still matches."""
        return await self._settle(delivery, "pending")

    async def _lock_delivery_row(self, task_id: UUID) -> bool:
        # A deadline predicate in UPDATE can be evaluated before waiting for a
        # row lock. Lock by ID first, then evaluate expiry in a new statement.
        row = await self._connection.fetchrow(
            f"SELECT task_id FROM {self._tasks} WHERE task_id=$1 FOR UPDATE",  # noqa: S608
            task_id,
        )
        _cancel()
        if row is None:
            return False
        if not isinstance(row["task_id"], UUID) or row["task_id"] != task_id:
            raise ValueError("Invalid task lock acknowledgement")
        return True

    async def _settle(self, delivery: PostgresLeaseDelivery, state: str) -> bool:
        delivery = self._delivery(delivery)
        async with self._transaction():
            if not await self._lock_delivery_row(delivery.task_id):
                return False
            row = await self._connection.fetchrow(
                f"UPDATE {self._tasks} SET state=$5,claim_id=NULL,deadline=NULL "  # noqa: S608
                "WHERE task_id=$1 AND claim_id=$2 AND generation=$3 AND deadline=$4 "
                "AND state='leased' AND deadline > clock_timestamp() RETURNING task_id,state,generation,claim_id,deadline",
                delivery.task_id,
                delivery.claim_id,
                delivery.generation,
                delivery.deadline,
                state,
            )
            _cancel()
            if row is None:
                return False
            if (
                row["task_id"] != delivery.task_id
                or row["state"] != state
                or row["generation"] != delivery.generation
                or row["claim_id"] is not None
                or row["deadline"] is not None
            ):
                raise ValueError("Invalid settlement acknowledgement")
            return True

    async def renew(
        self, delivery: PostgresLeaseDelivery, *, lease_ms: int
    ) -> PostgresLeaseDelivery | None:
        """Extend a matching lease and return a new deadline-sensitive receipt."""
        delivery = self._delivery(delivery)
        duration = _duration(lease_ms)
        async with self._transaction():
            if not await self._lock_delivery_row(delivery.task_id):
                return None
            row = await self._connection.fetchrow(
                f"UPDATE {self._tasks} SET deadline=GREATEST(deadline+interval '1 microsecond', "  # noqa: S608
                "clock_timestamp()+($5::bigint*interval '1 millisecond')) "
                "WHERE task_id=$1 AND claim_id=$2 AND generation=$3 AND deadline=$4 "
                "AND state='leased' AND deadline > clock_timestamp() "
                "RETURNING task_id,payload,priority,state,generation,claim_id,deadline,clock_timestamp() AS now",
                delivery.task_id,
                delivery.claim_id,
                delivery.generation,
                delivery.deadline,
                duration,
            )
            _cancel()
            if row is None:
                return None
            item = _inspection(row)
            if (
                item.task_id != delivery.task_id
                or item.claim_id != delivery.claim_id
                or item.generation != delivery.generation
                or item.state != "leased"
                or item.deadline is None
                or item.deadline <= delivery.deadline
            ):
                raise ValueError("Invalid renewal acknowledgement")
            return PostgresLeaseDelivery(
                self._queue_id,
                item.task_id,
                delivery.claim_id,
                item.generation,
                item.deadline,
                item.payload,
                item.priority,
            )
