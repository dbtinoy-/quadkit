"""Explicit, transactional provisioning for a PostgreSQL publication feed.

Provisioning is not a migration or proof of a secure deployment. It does not
validate historic checkpoint completeness, writers' privileges, replication,
or the source event payloads. See the events guide before use.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from quadkit.contracts.data.identifiers import Table
from quadkit.events.exceptions import EventStoreError

__all__ = ["InstalledPublicationSchema", "install_publication_schema"]

_TRIGGER = "quadkit_publication_retention"


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _terminate(connection: Any) -> None:
    try:
        terminate = getattr(connection, "terminate", None)
        if callable(terminate):
            terminate()
    except Exception:  # noqa: BLE001 — preserve cancellation
        pass


@dataclass(frozen=True)
class InstalledPublicationSchema:
    """Identifiers created by one installation, for operator inventory."""

    schema: str
    source_table: str
    feed_table: str
    counter_table: str
    guard_function: str
    trigger: str = _TRIGGER


def _validated_columns(rows: Any) -> None:
    if type(rows) is not list:
        raise EventStoreError("Invalid publication source schema")
    columns: dict[str, tuple[str, bool, bool]] = {}
    try:
        for row in rows:
            name, kind, notnull, hasdefault = (
                row["name"],
                row["kind"],
                row["notnull"],
                row["hasdefault"],
            )
            if (
                type(name) is not str
                or name in columns
                or type(kind) is not str
                or type(notnull) is not bool
                or type(hasdefault) is not bool
            ):
                raise ValueError("Invalid column")
            columns[name] = (kind, notnull, hasdefault)
        expected = {
            "global_sequence": {"bigint"},
            "stream_id": {"text"},
            "stream_version": {"integer", "bigint"},
            "event_id": {"text"},
            "event_type": {"text"},
            "event_data": {"text", "bytea"},
            "metadata": {"text", "bytea"},
            "timestamp": {"timestamp with time zone"},
        }
        for name, kinds in expected.items():
            if name not in columns or columns[name][0] not in kinds:
                raise ValueError("Missing column")
            if name != "timestamp" and not columns[name][1]:
                raise ValueError("Nullable column")
        if not columns["global_sequence"][2]:
            raise ValueError("Missing sequence default")
    except Exception:  # noqa: BLE001 — catalog data may be private
        raise EventStoreError("Invalid publication source schema") from None


async def install_publication_schema(
    connection: Any,
    *,
    events_table: str,
    feed_table: str,
    counter_table: str,
) -> InstalledPublicationSchema:
    """Create a fresh feed and retention triggers while locking the source.

    This deliberately refuses an existing feed or guard; it never replaces,
    repairs, migrates or drops existing objects. The connection must be idle
    and exclusively owned. On cancellation it is best-effort terminated.
    """
    events, feed, counter = (
        Table(name) for name in (events_table, feed_table, counter_table)
    )
    if len({events.name, feed.name, counter.name}) != 3:
        raise ValueError("source, feed and counter tables must be distinct")
    try:
        state = connection.is_in_transaction()
    except Exception:  # noqa: BLE001 — connection errors can contain private data
        raise EventStoreError("Could not inspect publication connection") from None
    if type(state) is not bool or state:
        raise EventStoreError(
            "Publication installation requires a dedicated idle connection"
        )

    async def execute(statement: str, expected: str) -> None:
        acknowledgement = await connection.execute(statement)
        _raise_if_cancelling()
        if type(acknowledgement) is not str or acknowledgement != expected:
            raise EventStoreError("Invalid publication installation acknowledgement")

    try:
        _raise_if_cancelling()
        async with connection.transaction(isolation="read_committed"):
            _raise_if_cancelling()
            identity = await connection.fetchrow(
                "SELECT c.oid::bigint AS oid, n.nspname AS schema, current_schema() AS current_schema, "
                "c.relkind::text AS kind, c.relpersistence::text AS persistence, "
                "c.relrowsecurity AS rls, c.relforcerowsecurity AS force_rls, "
                "pg_is_in_recovery() AS in_recovery "
                "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = pg_catalog.to_regclass($1)",
                str(events),
            )
            _raise_if_cancelling()
            if (
                identity is None
                or type(identity["oid"]) is not int
                or type(identity["schema"]) is not str
                or identity["schema"] != identity["current_schema"]
                or identity["kind"] != "r"
                or identity["persistence"] != "p"
                or identity["rls"] is not False
                or identity["force_rls"] is not False
                or identity["in_recovery"] is not False
            ):
                raise EventStoreError("Unsupported publication source relation")
            schema = Table(identity["schema"])
            qualified = lambda name: f"{schema}.{name}"  # noqa: E731
            source_name, feed_name, counter_name = map(
                qualified, (events, feed, counter)
            )
            digest = sha256(f"{schema.name}:{events.name}".encode()).hexdigest()[:24]
            function = Table(f"quadkit_pub_guard_{digest}")
            function_name = qualified(function)
            trigger = str(Table(_TRIGGER))
            await execute(
                f"LOCK TABLE {source_name} IN ACCESS EXCLUSIVE MODE", "LOCK TABLE"
            )  # noqa: S608 — validated identifiers
            _raise_if_cancelling()
            locked = await connection.fetchrow(
                "SELECT c.oid::bigint AS oid, n.nspname AS schema, "
                "c.relkind::text AS kind, c.relpersistence::text AS persistence, "
                "c.relrowsecurity AS rls, c.relforcerowsecurity AS force_rls "
                "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = pg_catalog.to_regclass($1)",
                source_name,
            )
            _raise_if_cancelling()
            if (
                locked is None
                or locked["oid"] != identity["oid"]
                or locked["schema"] != schema.name
                or locked["kind"] != "r"
                or locked["persistence"] != "p"
                or locked["rls"] is not False
                or locked["force_rls"] is not False
            ):
                raise EventStoreError("Publication source relation changed")
            columns = await connection.fetch(
                "SELECT attname AS name, pg_catalog.format_type(atttypid, atttypmod) AS kind, "
                "attnotnull AS notnull, atthasdef AS hasdefault "
                "FROM pg_catalog.pg_attribute WHERE attrelid = $1::oid AND attnum > 0 AND NOT attisdropped",
                identity["oid"],
            )
            _raise_if_cancelling()
            _validated_columns(columns)
            indexes = await connection.fetchrow(
                "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_index i "
                "WHERE i.indrelid=$1::oid AND i.indisunique AND i.indisvalid AND i.indisready AND i.indislive "
                "AND i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts=1 "
                "AND i.indkey[0]=(SELECT attnum FROM pg_catalog.pg_attribute WHERE attrelid=$1::oid AND attname='global_sequence')) AS seq_unique, "
                "EXISTS (SELECT 1 FROM pg_catalog.pg_index i "
                "WHERE i.indrelid=$1::oid AND i.indisunique AND i.indisvalid AND i.indisready AND i.indislive "
                "AND i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts=2 "
                "AND i.indkey[0]=(SELECT attnum FROM pg_catalog.pg_attribute WHERE attrelid=$1::oid AND attname='stream_id') "
                "AND i.indkey[1]=(SELECT attnum FROM pg_catalog.pg_attribute WHERE attrelid=$1::oid AND attname='stream_version')) AS stream_unique",
                identity["oid"],
            )
            _raise_if_cancelling()
            if (
                indexes is None
                or indexes["seq_unique"] is not True
                or indexes["stream_unique"] is not True
            ):
                raise EventStoreError(
                    "Publication source requires unique event and stream indexes"
                )
            invalid = await connection.fetchval(
                f"SELECT EXISTS (SELECT 1 FROM {source_name} WHERE global_sequence <= 0 OR stream_version <= 0 OR stream_id = '' OR event_type = '')"  # noqa: S608 — validated identifier
            )
            _raise_if_cancelling()
            if type(invalid) is not bool or invalid:
                raise EventStoreError("Invalid retained publication source history")
            await execute(
                f"CREATE TABLE {counter_name} (id SMALLINT PRIMARY KEY CHECK (id = 1), "  # noqa: S608 — validated identifier
                "position BIGINT NOT NULL CHECK (position >= 0))",
                "CREATE TABLE",
            )
            _raise_if_cancelling()
            await execute(f"INSERT INTO {counter_name} VALUES (1, 0)", "INSERT 0 1")  # noqa: S608
            _raise_if_cancelling()
            await execute(
                f"CREATE TABLE {feed_name} (position BIGINT PRIMARY KEY CHECK (position > 0), "  # noqa: S608 — validated identifiers
                f"source_sequence BIGINT NOT NULL UNIQUE REFERENCES {source_name}(global_sequence) ON DELETE RESTRICT)",
                "CREATE TABLE",
            )
            _raise_if_cancelling()
            await execute(
                f"CREATE FUNCTION {function_name}() RETURNS trigger LANGUAGE plpgsql AS $$ "  # noqa: S608 — validated identifier
                "BEGIN RAISE EXCEPTION 'publication history is immutable'; END $$",
                "CREATE FUNCTION",
            )
            _raise_if_cancelling()
            for table, operations in (
                (source_name, "UPDATE OR DELETE OR TRUNCATE"),
                (feed_name, "UPDATE OR DELETE OR TRUNCATE"),
                (counter_name, "DELETE OR TRUNCATE"),
            ):
                await execute(
                    f"CREATE TRIGGER {trigger} BEFORE {operations} ON {table} "  # noqa: S608 — validated identifiers and fixed operations
                    f"FOR EACH STATEMENT EXECUTE FUNCTION {function_name}()",
                    "CREATE TRIGGER",
                )
                _raise_if_cancelling()
            for table in (feed_name, counter_name):
                await execute(f"REVOKE ALL ON TABLE {table} FROM PUBLIC", "REVOKE")  # noqa: S608
                _raise_if_cancelling()
            await execute(
                f"REVOKE ALL ON FUNCTION {function_name}() FROM PUBLIC", "REVOKE"
            )  # noqa: S608
            _raise_if_cancelling()
            result = InstalledPublicationSchema(
                schema.name, events.name, feed.name, counter.name, function.name
            )
        _raise_if_cancelling()
        return result  # noqa: RET504 — make the transaction's commit boundary explicit
    except asyncio.CancelledError:
        _terminate(connection)
        raise
    except Exception as exc:  # noqa: BLE001 — database errors may expose sensitive values
        try:
            _raise_if_cancelling()
        except asyncio.CancelledError:
            _terminate(connection)
            raise
        if isinstance(exc, EventStoreError):
            raise
        raise EventStoreError(
            "Publication installation failed; outcome unknown"
        ) from None
