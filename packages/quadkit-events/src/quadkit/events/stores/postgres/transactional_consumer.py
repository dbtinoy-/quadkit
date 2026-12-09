"""PostgreSQL feed processing with fenced checkpoints and transactional effects.

Only effects executed using the supplied connection in the same transaction can
participate. See the guide for deployment, identity, retention and failover
requirements. This is separate from EventSubscriber and its lease contract.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import inspect
import math
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from quadkit.contracts.data.identifiers import Table
from quadkit.events.exceptions import EventStoreError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = [
    "FencedPublicationConsumer",
    "PublicationCheckpointInspection",
    "PublicationLease",
    "install_fenced_checkpoint_schema",
]

_MAX = 2**63 - 1
_MAX_MIGRATION_EVENTS = 100_000


def _names(*names: str) -> list[str]:
    identifiers = [Table(name) for name in names]
    if len({item.name for item in identifiers}) != len(identifiers):
        raise ValueError("Publication and checkpoint table names must be distinct")
    return [str(item) for item in identifiers]


def _uuid(value: Any, name: str) -> UUID:
    if type(value) is not UUID or value.int == 0:
        raise ValueError(f"{name} must be a nonzero UUID")
    return value


def _name(value: Any) -> str:
    if type(value) is not str or not value.strip() or len(value.encode("utf-8")) > 512:
        raise ValueError(
            "consumer name must be a nonempty UTF-8 string of at most 512 bytes"
        )
    return value


def _ttl(value: Any) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not 0.01 <= value <= 86400
    ):
        raise ValueError("lease duration must be between 0.01 and 86400 seconds")
    return float(value)


def _position(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= _MAX:
        raise ValueError("checkpoint position must be a nonnegative BIGINT")
    return value


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _terminate(connection: Any) -> None:
    try:
        terminate = getattr(connection, "terminate", None)
        if callable(terminate):
            terminate()
    except Exception:  # noqa: BLE001 — never mask cancellation
        pass


def _idle(connection: Any) -> None:
    try:
        active = connection.is_in_transaction()
    except Exception:  # noqa: BLE001 — redact driver details
        raise EventStoreError("Could not inspect consumer connection") from None
    if type(active) is not bool or active:
        raise EventStoreError("Consumer requires a dedicated idle connection")


@dataclass(frozen=True)
class PublicationLease:
    """Claim identity and checkpoint at acquisition or renewal."""

    feed_id: UUID
    consumer: str
    owner: UUID
    token: int
    position: int
    expires_at: datetime


@dataclass(frozen=True)
class PublicationCheckpointInspection:
    """Sensitive point-in-time checkpoint metadata, not proof of effects."""

    feed_id: UUID
    consumer: str
    position: int
    token: int
    owner: UUID | None
    expires_at: datetime | None
    observed_at: datetime
    state: Literal["unowned", "owned", "expired"]


def _checkpoint_value(row: Any) -> dict[str, Any]:
    value = dict(row)
    if (
        type(value.get("position")) is not int
        or not 0 <= value["position"] <= _MAX
        or type(value.get("token")) is not int
        or not 0 <= value["token"] <= _MAX
        or not isinstance(value.get("now"), datetime)
        or value["now"].utcoffset() is None
    ):
        raise EventStoreError("Invalid fenced checkpoint")
    if value.get("owner") is None:
        if value.get("expires_at") is not None:
            raise EventStoreError("Invalid fenced checkpoint")
    elif (
        not isinstance(value["owner"], UUID)
        or value["owner"].int == 0
        or value["token"] == 0
        or not isinstance(value.get("expires_at"), datetime)
        or value["expires_at"].utcoffset() is None
    ):
        raise EventStoreError("Invalid fenced checkpoint")
    return value


async def install_fenced_checkpoint_schema(
    connection: Any,
    *,
    checkpoint_table: str,
    metadata_table: str,
    events_table: str,
    feed_table: str,
    counter_table: str,
    feed_id: UUID,
) -> None:
    """Create fresh checkpoint tables bound to one provisioned feed incarnation.

    Names must resolve to distinct relations in the current schema on the
    primary. Caller must fence writers, reconcile history and allocate a new
    UUID for each feed incarnation. This is not an automatic migration.
    """
    _uuid(feed_id, "feed_id")
    cp, meta, events, feed, counter = _names(
        checkpoint_table, metadata_table, events_table, feed_table, counter_table
    )
    _idle(connection)
    try:
        _raise_if_cancelling()
        async with connection.transaction(isolation="read_committed"):
            _raise_if_cancelling()
            locked = await connection.execute(
                f"LOCK TABLE {events}, {feed}, {counter} IN ACCESS SHARE MODE"  # noqa: S608 — validated identifiers
            )
            _raise_if_cancelling()
            if type(locked) is not str or locked != "LOCK TABLE":
                raise EventStoreError("Invalid checkpoint installation acknowledgement")
            identities = await connection.fetchrow(
                "SELECT pg_is_in_recovery() AS replica, current_schema() AS schema, "
                "to_regclass($1)::oid::bigint AS events, to_regclass($2)::oid::bigint AS feed, to_regclass($3)::oid::bigint AS counter",
                events,
                feed,
                counter,
            )
            _raise_if_cancelling()
            if (
                identities is None
                or identities["replica"] is not False
                or any(
                    type(identities[k]) is not int
                    for k in ("events", "feed", "counter")
                )
            ):
                raise EventStoreError("Invalid publication feed identity")
            # Verify all three resolved objects are ordinary permanent tables in
            # the schema where unqualified CREATE TABLE will place the metadata.
            relations = await connection.fetch(
                "SELECT c.oid::bigint AS oid, n.nspname AS schema, c.relkind::text AS kind, "
                "c.relpersistence::text AS persistence, c.relrowsecurity AS rls, c.relforcerowsecurity AS force_rls "
                "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                "WHERE c.oid = ANY($1::oid[])",
                [identities["events"], identities["feed"], identities["counter"]],
            )
            _raise_if_cancelling()
            if len(relations) != 3 or any(
                r["schema"] != identities["schema"]
                or r["kind"] != "r"
                or r["persistence"] != "p"
                or r["rls"] is not False
                or r["force_rls"] is not False
                for r in relations
            ):
                raise EventStoreError("Unsupported publication feed relations")
            for statement, expected in (
                (
                    (
                        f"CREATE TABLE {meta} (id SMALLINT PRIMARY KEY CHECK (id=1), feed_id UUID NOT NULL, "
                        "events_oid BIGINT NOT NULL, feed_oid BIGINT NOT NULL, counter_oid BIGINT NOT NULL, "
                        "checkpoint_oid BIGINT NOT NULL, metadata_oid BIGINT NOT NULL)"
                    ),
                    "CREATE TABLE",
                ),
                (
                    (
                        f"CREATE TABLE {cp} (name TEXT PRIMARY KEY, position BIGINT NOT NULL CHECK(position >= 0), "
                        "token BIGINT NOT NULL CHECK(token >= 0), owner UUID, expires_at TIMESTAMPTZ, "
                        "CHECK ((owner IS NULL) = (expires_at IS NULL)))"
                    ),
                    "CREATE TABLE",
                ),
            ):
                status = await connection.execute(statement)
                _raise_if_cancelling()
                if type(status) is not str or status != expected:
                    raise EventStoreError(
                        "Invalid checkpoint installation acknowledgement"
                    )
            inserted = await connection.fetchval(
                f"INSERT INTO {meta} (id, feed_id, events_oid, feed_oid, counter_oid, checkpoint_oid, metadata_oid) "  # noqa: S608 — validated identifier
                "VALUES (1, $1, $2, $3, $4, to_regclass($5)::oid::bigint, to_regclass($6)::oid::bigint) RETURNING feed_id",
                feed_id,
                identities["events"],
                identities["feed"],
                identities["counter"],
                cp,
                meta,
            )
            _raise_if_cancelling()
            if inserted != feed_id or not isinstance(inserted, UUID):
                raise EventStoreError("Invalid checkpoint installation acknowledgement")
            for table in (cp, meta):
                result = await connection.execute(
                    f"REVOKE ALL ON TABLE {table} FROM PUBLIC"
                )  # noqa: S608
                _raise_if_cancelling()
                if result != "REVOKE" or type(result) is not str:
                    raise EventStoreError(
                        "Invalid checkpoint installation acknowledgement"
                    )
            _raise_if_cancelling()
        _raise_if_cancelling()
    except asyncio.CancelledError:
        _terminate(connection)
        raise
    except EventStoreError:
        try:
            _raise_if_cancelling()
        except asyncio.CancelledError:
            _terminate(connection)
            raise
        raise
    except Exception:  # noqa: BLE001 — driver error text can contain private details
        try:
            _raise_if_cancelling()
        except asyncio.CancelledError:
            _terminate(connection)
            raise
        raise EventStoreError(
            "Checkpoint installation failed; outcome unknown"
        ) from None


class FencedPublicationConsumer:
    """Own and transactionally process one unpartitioned publication feed."""

    def __init__(
        self,
        connection: Any,
        *,
        checkpoint_table: str,
        metadata_table: str,
        events_table: str,
        feed_table: str,
        counter_table: str,
        feed_id: UUID,
    ) -> None:
        self._feed_id = _uuid(feed_id, "feed_id")
        self._cp, self._meta, self._events, self._feed, self._counter = _names(
            checkpoint_table, metadata_table, events_table, feed_table, counter_table
        )
        self._connection = connection
        self._lock = asyncio.Lock()
        self._cancelled = False

    @asynccontextmanager
    async def _transaction(
        self,
        *,
        isolation: Literal["read_committed", "repeatable_read"] = "read_committed",
    ) -> AsyncIterator[None]:
        async with self._lock:
            if self._cancelled:
                raise EventStoreError(
                    "Consumer connection must be replaced after cancellation"
                )
            _idle(self._connection)
            try:
                _raise_if_cancelling()
                async with self._connection.transaction(isolation=isolation):
                    _raise_if_cancelling()
                    # ROW EXCLUSIVE remains compatible with ordinary writers but
                    # blocks ALTER TABLE ... DISABLE TRIGGER, which ACCESS SHARE
                    # alone does not block. Checkpoints need only ACCESS SHARE.
                    for tables, mode in (
                        (
                            f"{self._events}, {self._feed}, {self._counter}",
                            "ROW EXCLUSIVE",
                        ),
                        (f"{self._cp}, {self._meta}", "ACCESS SHARE"),
                    ):
                        result = await self._connection.execute(
                            f"LOCK TABLE {tables} IN {mode} MODE"  # noqa: S608 — validated identifiers and fixed modes
                        )
                        _raise_if_cancelling()
                        if type(result) is not str or result != "LOCK TABLE":
                            raise EventStoreError(
                                "Invalid consumer lock acknowledgement"
                            )
                    await self._verify_identity()
                    _raise_if_cancelling()
                    yield
                    _raise_if_cancelling()
                _raise_if_cancelling()
            except asyncio.CancelledError:
                self._cancelled = True
                _terminate(self._connection)
                raise
            except Exception as exc:  # noqa: BLE001 — driver and callback details can be private
                try:
                    _raise_if_cancelling()
                except asyncio.CancelledError:
                    self._cancelled = True
                    _terminate(self._connection)
                    raise
                if isinstance(exc, EventStoreError):
                    raise
                raise EventStoreError(
                    "Fenced publication operation failed; outcome unknown"
                ) from None

    async def _verify_identity(self) -> None:
        row = await self._connection.fetchrow(
            f"SELECT feed_id, events_oid, feed_oid, counter_oid, checkpoint_oid, metadata_oid, pg_is_in_recovery() AS replica, "  # noqa: S608 — validated table
            "to_regclass($1)::oid::bigint AS events, to_regclass($2)::oid::bigint AS feed, "
            "to_regclass($3)::oid::bigint AS counter, to_regclass($4)::oid::bigint AS checkpoint, "
            "to_regclass($5)::oid::bigint AS metadata "
            f"FROM {self._meta} WHERE id=1",
            self._events,
            self._feed,
            self._counter,
            self._cp,
            self._meta,
        )
        _raise_if_cancelling()
        if (
            row is None
            or row["feed_id"] != self._feed_id
            or row["replica"] is not False
            or any(
                type(row[key]) is not int or row[key] != row[f"{key}_oid"]
                for key in ("events", "feed", "counter", "checkpoint", "metadata")
            )
        ):
            raise EventStoreError(
                "Publication feed identity does not match checkpoint schema"
            )
        # The relation locks acquired before this check prevent concurrent
        # conflicting ALTER TABLE or replacement until this transaction ends.
        # Verify each relation rather than trusting provisioning-time properties.
        identities = [
            row[key] for key in ("events", "feed", "counter", "checkpoint", "metadata")
        ]
        relations = await self._connection.fetch(
            "SELECT c.oid::bigint AS oid, c.relname AS name, n.nspname AS schema, current_schema() AS current_schema, "
            "c.relkind::text AS kind, c.relpersistence::text AS persistence, "
            "c.relrowsecurity AS rls, c.relforcerowsecurity AS force_rls "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.oid = ANY($1::oid[])",
            identities,
        )
        _raise_if_cancelling()
        if (
            len(relations) != 5
            or {relation["oid"] for relation in relations} != set(identities)
            or any(
                type(relation["schema"]) is not str
                or relation["schema"] != relation["current_schema"]
                or relation["kind"] != "r"
                or relation["persistence"] != "p"
                or relation["rls"] is not False
                or relation["force_rls"] is not False
                for relation in relations
            )
        ):
            raise EventStoreError("Unsupported publication feed relations")
        source = next(
            relation for relation in relations if relation["oid"] == identities[0]
        )
        if type(source["name"]) is not str:
            raise EventStoreError("Invalid publication retention guards")
        function_name = (
            "quadkit_pub_guard_"
            + sha256(f"{source['schema']}:{source['name']}".encode()).hexdigest()[:24]
        )
        guards = await self._connection.fetch(
            "SELECT t.tgrelid::bigint AS oid, t.tgtype::integer AS kind, "
            "t.tgenabled::text AS enabled, p.proname AS function_name, "
            "n.nspname AS function_schema, p.pronargs AS arguments, "
            "p.prosrc AS body, l.lanname AS language, "
            "current_setting('session_replication_role') AS replication_role "
            "FROM pg_catalog.pg_trigger t "
            "JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid "
            "JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace "
            "JOIN pg_catalog.pg_language l ON l.oid=p.prolang "
            "WHERE t.tgrelid = ANY($1::oid[]) AND NOT t.tgisinternal "
            "AND t.tgname='quadkit_publication_retention'",
            identities[:3],
        )
        _raise_if_cancelling()
        expected = {identities[0]: 58, identities[1]: 58, identities[2]: 42}
        if (
            len(guards) != 3
            or {guard["oid"] for guard in guards} != set(expected)
            or any(
                guard["kind"] != expected[guard["oid"]]
                or guard["enabled"] not in ("O", "A")
                or guard["function_name"] != function_name
                or guard["function_schema"] != source["schema"]
                or guard["arguments"] != 0
                or guard["language"] != "plpgsql"
                or guard["body"]
                != " BEGIN RAISE EXCEPTION 'publication history is immutable'; END "
                or guard["replication_role"] not in ("origin", "local")
                for guard in guards
            )
        ):
            raise EventStoreError("Invalid publication retention guards")

    async def _locked(self, name: str) -> dict[str, Any]:
        row = await self._connection.fetchrow(
            f"SELECT name FROM {self._cp} WHERE name=$1 FOR UPDATE", name
        )  # noqa: S608
        _raise_if_cancelling()
        if row is None or row["name"] != name:
            raise EventStoreError("Missing fenced checkpoint")
        # Re-read *after* the row lock: a clock value selected while waiting for
        # a lock could already be stale by the time the row becomes writable.
        row = await self._connection.fetchrow(
            f"SELECT position, token, owner, expires_at, clock_timestamp() AS now FROM {self._cp} WHERE name=$1",
            name,
        )  # noqa: S608
        _raise_if_cancelling()
        if row is None:
            raise EventStoreError("Missing fenced checkpoint")
        return _checkpoint_value(row)

    def _lease(self, lease: Any) -> PublicationLease:
        if type(lease) is not PublicationLease or lease.feed_id != self._feed_id:
            raise ValueError("lease must belong to this publication feed")
        _name(lease.consumer)
        _uuid(lease.owner, "owner")
        if type(lease.token) is not int or not 1 <= lease.token <= _MAX:
            raise ValueError("lease token must be a positive BIGINT")
        return lease

    @staticmethod
    def _owned(row: dict[str, Any], lease: PublicationLease, *, live: bool) -> None:
        if (
            row["owner"] != lease.owner
            or row["token"] != lease.token
            or (live and (row["expires_at"] is None or row["expires_at"] <= row["now"]))
        ):
            raise EventStoreError("Publication lease is expired or no longer owned")

    @staticmethod
    def _migration_manifest(processed_source_sequences: list[int]) -> list[int]:
        if (
            type(processed_source_sequences) is not list
            or len(processed_source_sequences) > _MAX_MIGRATION_EVENTS
        ):
            raise ValueError("processed source manifest must be a bounded list")
        manifest = processed_source_sequences.copy()
        if any(type(value) is not int or not 1 <= value <= _MAX for value in manifest):
            raise ValueError("processed source manifest contains invalid sequences")
        if len(set(manifest)) != len(manifest):
            raise ValueError("processed source manifest contains duplicate sequences")
        return manifest

    async def inspect_checkpoint(
        self, name: str
    ) -> PublicationCheckpointInspection | None:
        """Observe a named checkpoint without creating or claiming it.

        This read is not a feed audit, ownership fence, or proof of effects. It
        exposes sensitive ownership capabilities and can become stale immediately.
        """
        name = _name(name)
        async with self._transaction():
            row = await self._connection.fetchrow(
                f"SELECT name, position, token, owner, expires_at, clock_timestamp() AS now FROM {self._cp} WHERE name=$1",  # noqa: S608 — validated table
                name,
            )
            _raise_if_cancelling()
            if row is None:
                return None
            if row["name"] != name:
                raise EventStoreError("Invalid checkpoint identity")
            value = _checkpoint_value(row)
            state: Literal["unowned", "owned", "expired"]
            if value["owner"] is None:
                state = "unowned"
            elif value["expires_at"] <= value["now"]:
                state = "expired"
            else:
                state = "owned"
            return PublicationCheckpointInspection(
                self._feed_id,
                name,
                value["position"],
                value["token"],
                value["owner"],
                value["expires_at"],
                value["now"],
                state,
            )

    async def audit_verified_checkpoint(
        self, processed_source_sequences: list[int]
    ) -> tuple[int, int]:
        """Audit a proposed manifest without creating a checkpoint.

        Return (processed prefix length, retained feed count), observed while
        table locks are held. This is point-in-time evidence, not a fence,
        proof of effects, or a substitute for repeating the audit at cutover.
        """
        manifest = self._migration_manifest(processed_source_sequences)
        async with self._transaction():
            return await self._audit_migration_manifest(manifest)

    async def _audit_migration_manifest(self, manifest: list[int]) -> tuple[int, int]:
        position = len(manifest)
        # Acquire after identity checks and before any audit statement, so
        # READ COMMITTED sees writers/publishers which finished while we
        # waited. These table locks block new writes through checkpoint commit.
        status = await self._connection.execute(
            f"LOCK TABLE {self._events}, {self._feed}, {self._counter} IN SHARE MODE"  # noqa: S608 — validated identifiers
        )
        _raise_if_cancelling()
        if type(status) is not str or status != "LOCK TABLE":
            raise EventStoreError("Invalid migration lock acknowledgement")
        row = await self._connection.fetchrow(
            f"SELECT (SELECT position FROM {self._counter} WHERE id=1) AS counter, "  # noqa: S608 — validated identifiers
            f"(SELECT count(*) FROM {self._events}) AS source_count, "
            f"(SELECT count(*) FROM {self._feed}) AS feed_count, "
            f"(SELECT count(DISTINCT position) FROM {self._feed}) AS positions, "
            f"(SELECT count(DISTINCT source_sequence) FROM {self._feed}) AS sources, "
            f"(SELECT min(position) FROM {self._feed}) AS min_position, "
            f"(SELECT max(position) FROM {self._feed}) AS max_position, "
            f"(SELECT count(*) FROM {self._events} e WHERE NOT EXISTS "
            f"(SELECT 1 FROM {self._feed} f WHERE f.source_sequence=e.global_sequence)) AS pending, "
            f"(SELECT count(*) FROM {self._feed} f WHERE NOT EXISTS "
            f"(SELECT 1 FROM {self._events} e WHERE e.global_sequence=f.source_sequence)) AS orphaned, "
            f"(SELECT count(*) FROM unnest($2::bigint[]) AS m(source_sequence) "
            f"JOIN {self._feed} f ON f.source_sequence=m.source_sequence "
            "WHERE f.position <= $1) AS matched",
            position,
            manifest,
        )
        _raise_if_cancelling()
        fields = (
            "counter",
            "source_count",
            "feed_count",
            "positions",
            "sources",
            "pending",
            "orphaned",
            "matched",
        )
        if row is None or any(
            type(row[key]) is not int or row[key] < 0 for key in fields
        ):
            raise EventStoreError("Invalid publication migration audit")
        count = row["feed_count"]
        if (
            row["counter"] != count
            or row["source_count"] != count
            or row["positions"] != count
            or row["sources"] != count
            or row["pending"] != 0
            or row["orphaned"] != 0
            or row["min_position"] != (1 if count else None)
            or row["max_position"] != (count if count else None)
        ):
            raise EventStoreError("Publication feed is incomplete or inconsistent")
        if position > count or row["matched"] != position:
            raise EventStoreError("Processed effects manifest is not a feed prefix")
        return position, count

    async def seed_verified_checkpoint(
        self, name: str, processed_source_sequences: list[int]
    ) -> int:
        """Seed a fresh checkpoint from an independently verified effects manifest.

        The manifest must contain *all* source sequences whose effects were
        already applied, exactly once. It must match a complete prefix of a
        fully published, internally consistent retained feed. This cannot verify
        effects or historic completeness; operators must fence old/new workers
        and writers and independently reconcile both before and after cutover.
        """
        name = _name(name)
        manifest = self._migration_manifest(processed_source_sequences)
        async with self._transaction():
            position, _ = await self._audit_migration_manifest(manifest)
            inserted = await self._connection.fetchrow(
                f"INSERT INTO {self._cp} (name, position, token) VALUES ($1, $2, 0) "  # noqa: S608 — validated identifier
                "ON CONFLICT (name) DO NOTHING RETURNING name, position, token, owner, expires_at",
                name,
                position,
            )
            _raise_if_cancelling()
            if inserted is None:
                raise EventStoreError(
                    "Checkpoint already exists or insert was suppressed"
                )
            if (
                inserted["name"] != name
                or type(inserted["position"]) is not int
                or inserted["position"] != position
                or type(inserted["token"]) is not int
                or inserted["token"] != 0
                or inserted["owner"] is not None
                or inserted["expires_at"] is not None
            ):
                raise EventStoreError(
                    "Invalid checkpoint seed acknowledgement; outcome unknown"
                )
            return position

    async def claim(
        self, name: str, owner: UUID, duration: float = 30.0
    ) -> PublicationLease | None:
        """Claim a checkpoint, creating a missing name at position zero."""
        return await self._claim(name, owner, duration, create=True, expected=None)

    async def claim_existing(
        self,
        name: str,
        owner: UUID,
        duration: float = 30.0,
        *,
        expected: PublicationCheckpointInspection | None = None,
    ) -> PublicationLease | None:
        """Claim an existing checkpoint, optionally comparing an observation.

        A missing or changed checkpoint is an error. The comparison is not an
        effect fence or proof of history; see the guide for its limitations.
        """
        return await self._claim(name, owner, duration, create=False, expected=expected)

    async def _claim(
        self,
        name: str,
        owner: UUID,
        duration: float,
        *,
        create: bool,
        expected: PublicationCheckpointInspection | None,
    ) -> PublicationLease | None:
        name, owner, duration = _name(name), _uuid(owner, "owner"), _ttl(duration)
        if expected is not None:
            try:
                if (
                    type(expected) is not PublicationCheckpointInspection
                    or expected.feed_id != self._feed_id
                    or expected.consumer != name
                ):
                    raise ValueError("Invalid checkpoint observation")
                value = _checkpoint_value(
                    {
                        "position": expected.position,
                        "token": expected.token,
                        "owner": expected.owner,
                        "expires_at": expected.expires_at,
                        "now": expected.observed_at,
                    }
                )
                observed_state = (
                    "unowned"
                    if value["owner"] is None
                    else "expired"
                    if value["expires_at"] <= value["now"]
                    else "owned"
                )
                if expected.state != observed_state:
                    raise ValueError("Invalid checkpoint observation")
            except Exception:  # noqa: BLE001 — observation values can be sensitive
                raise ValueError("Invalid checkpoint observation") from None
        async with self._transaction():
            if create:
                status = await self._connection.execute(
                    f"INSERT INTO {self._cp} (name, position, token) VALUES ($1, 0, 0) ON CONFLICT (name) DO NOTHING",
                    name,
                )  # noqa: S608
                _raise_if_cancelling()
                if type(status) is not str or status not in (
                    "INSERT 0 0",
                    "INSERT 0 1",
                ):
                    raise EventStoreError("Invalid fenced checkpoint acknowledgement")
            row = await self._locked(name)
            _raise_if_cancelling()
            if expected is not None and (
                row["position"] != expected.position
                or row["token"] != expected.token
                or row["owner"] != expected.owner
                or row["expires_at"] != expected.expires_at
            ):
                raise EventStoreError("Checkpoint changed since inspection")
            if row["owner"] is not None and row["expires_at"] > row["now"]:
                return None
            if row["token"] == _MAX:
                raise EventStoreError("Publication lease token exhausted")
            changed = await self._connection.fetchrow(
                f"UPDATE {self._cp} SET owner=$2, token=token+1, expires_at=clock_timestamp()+($3::double precision * interval '1 second') "  # noqa: S608
                "WHERE name=$1 AND token=$4 RETURNING position, token, owner, expires_at, clock_timestamp() AS now",
                name,
                owner,
                duration,
                row["token"],
            )
            _raise_if_cancelling()
            if (
                changed is None
                or changed["owner"] != owner
                or changed["token"] != row["token"] + 1
                or changed["position"] != row["position"]
                or changed["expires_at"] <= changed["now"]
            ):
                raise EventStoreError(
                    "Invalid fenced claim acknowledgement; outcome unknown"
                )
            return PublicationLease(
                self._feed_id,
                name,
                owner,
                changed["token"],
                changed["position"],
                changed["expires_at"],
            )

    async def renew(
        self, lease: PublicationLease, duration: float = 30.0
    ) -> PublicationLease:
        lease, duration = self._lease(lease), _ttl(duration)
        async with self._transaction():
            row = await self._locked(lease.consumer)
            _raise_if_cancelling()
            self._owned(row, lease, live=True)
            changed = await self._connection.fetchrow(
                f"UPDATE {self._cp} SET expires_at=clock_timestamp()+($4::double precision * interval '1 second') "  # noqa: S608
                "WHERE name=$1 AND owner=$2 AND token=$3 AND expires_at>clock_timestamp() "
                "RETURNING position, expires_at, clock_timestamp() AS now",
                lease.consumer,
                lease.owner,
                lease.token,
                duration,
            )
            _raise_if_cancelling()
            if (
                changed is None
                or changed["position"] != row["position"]
                or changed["expires_at"] <= changed["now"]
            ):
                raise EventStoreError(
                    "Publication lease renewal failed; outcome unknown"
                )
            return PublicationLease(
                self._feed_id,
                lease.consumer,
                lease.owner,
                lease.token,
                row["position"],
                changed["expires_at"],
            )

    async def release(self, lease: PublicationLease) -> None:
        lease = self._lease(lease)
        async with self._transaction():
            row = await self._locked(lease.consumer)
            _raise_if_cancelling()
            self._owned(row, lease, live=False)
            result = await self._connection.fetchval(
                f"UPDATE {self._cp} SET owner=NULL, expires_at=NULL WHERE name=$1 AND owner=$2 AND token=$3 RETURNING token",
                lease.consumer,
                lease.owner,
                lease.token,
            )  # noqa: S608
            _raise_if_cancelling()
            if type(result) is not int or result != lease.token:
                raise EventStoreError(
                    "Publication lease release failed; outcome unknown"
                )

    async def process_next(
        self,
        lease: PublicationLease,
        expected_position: int,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
    ) -> int | None:
        """Atomically commit one DB-only handler effect and its next checkpoint.

        The callback must use only the given connection's transaction for all
        effects and return None. External effects, explicit COMMIT, and work on
        other connections cannot be made atomic or fenced by this method.
        """
        lease, expected_position = self._lease(lease), _position(expected_position)
        if expected_position == _MAX:
            raise ValueError("checkpoint position is exhausted")
        if not callable(handler):
            raise TypeError("handler must be callable")
        async with self._transaction():
            row = await self._locked(lease.consumer)
            _raise_if_cancelling()
            self._owned(row, lease, live=True)
            if row["position"] != expected_position:
                raise EventStoreError("Fenced checkpoint position changed")
            target = expected_position + 1
            record = await self._connection.fetchrow(
                f"SELECT c.position AS highwater, f.position AS publication_position, e.global_sequence AS source_sequence, "  # noqa: S608 — validated tables
                "e.stream_id, e.stream_version, e.event_id, e.event_type, e.event_data, e.metadata, e.timestamp "
                f"FROM {self._counter} c LEFT JOIN {self._feed} f ON f.position=$1 "
                f"LEFT JOIN {self._events} e ON e.global_sequence=f.source_sequence WHERE c.id=1",
                target,
            )
            _raise_if_cancelling()
            if (
                record is None
                or type(record["highwater"]) is not int
                or record["highwater"] < 0
            ):
                raise EventStoreError("Invalid publication counter")
            if record["highwater"] < expected_position:
                raise EventStoreError(
                    "Fenced checkpoint is ahead of the publication feed"
                )
            if record["highwater"] < target:
                if record["publication_position"] is not None:
                    raise EventStoreError("Invalid publication counter")
                return None
            if (
                type(record["publication_position"]) is not int
                or record["publication_position"] != target
                or type(record["source_sequence"]) is not int
                or record["source_sequence"] < 1
                or type(record["stream_id"]) is not str
                or not record["stream_id"]
                or type(record["stream_version"]) is not int
                or record["stream_version"] < 1
                or type(record["event_id"]) is not str
                or not record["event_id"]
                or type(record["event_type"]) is not str
                or not record["event_type"]
                or not isinstance(record["event_data"], (bytes, str))
                or not isinstance(record["metadata"], (bytes, str))
                or (
                    record["timestamp"] is not None
                    and (
                        not isinstance(record["timestamp"], datetime)
                        or record["timestamp"].utcoffset() is None
                    )
                )
            ):
                raise EventStoreError("Missing or invalid publication event")
            result = handler(self._connection, dict(record))
            if not inspect.isawaitable(result):
                raise EventStoreError("Fenced handler must return an awaitable")
            result = await result
            _raise_if_cancelling()
            if result is not None:
                raise EventStoreError("Invalid fenced handler acknowledgement")
            if self._connection.is_in_transaction() is not True:
                raise EventStoreError(
                    "Fenced handler ended the transaction; outcome unknown"
                )
            changed = await self._connection.fetchval(
                f"UPDATE {self._cp} SET position=$4 WHERE name=$1 AND owner=$2 AND token=$3 AND position=$5 "  # noqa: S608
                "AND expires_at>clock_timestamp() RETURNING position",
                lease.consumer,
                lease.owner,
                lease.token,
                target,
                expected_position,
            )
            _raise_if_cancelling()
            if type(changed) is not int or changed != target:
                raise EventStoreError(
                    "Fenced checkpoint advance failed; outcome unknown"
                )
            return target
