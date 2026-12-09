"""Explicit local SQLite backend for JWT blacklist and one-time refresh claims.

This is a narrow JWT blacklist backend, not a general-purpose cache. Operators
must create or open a dedicated database explicitly before wiring it to Auth.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from quadkit.primitives import clock as ambient_clock

_SCHEMA = {
    "jwt_blacklist_metadata": "CREATE TABLE jwt_blacklist_metadata (singleton INTEGER NOT NULL PRIMARY KEY CHECK (singleton = 1), schema_version INTEGER NOT NULL CHECK (schema_version = 1))",
    "jwt_blacklist_entries": "CREATE TABLE jwt_blacklist_entries (key_hash TEXT NOT NULL PRIMARY KEY, expires_at REAL NOT NULL)",
}
_TOKEN_KEY = re.compile(r"jwt:blacklist:[0-9a-f]{64}\Z")
_USER_PREFIX = "jwt:blacklist:user:"


class SQLiteTokenBlacklist:
    """A dedicated local database shared by processes on one host.

    ``create_new`` exclusively creates a new file; ``open_existing`` validates an
    existing one. Operations never create, migrate, replace, or repair a database.
    Protect its parent directory and files; use a local filesystem with reliable
    SQLite locking and a consistent system clock. This object stores no raw JWTs,
    cache values or user identifiers, only hashes of blacklist keys and expiry.
    """

    def __init__(self, path: Path) -> None:
        if os.name != "posix" or not isinstance(path, Path) or not path.is_absolute():
            raise ValueError(
                "A POSIX host and an absolute dedicated SQLite blacklist path are required"
            )
        self._path = path

    @classmethod
    async def create_new(cls, path: Path) -> SQLiteTokenBlacklist:
        """Exclusively initialize a fresh database; never adopt an existing file.

        After a failure the new file may exist, possibly incomplete. Inspect it
        before retrying; the method never overwrites or deletes an existing file.
        """
        store = cls(path)
        await asyncio.to_thread(store._create_new)
        return store

    @classmethod
    async def open_existing(cls, path: Path) -> SQLiteTokenBlacklist:
        """Validate an existing database without migrating its schema.

        SQLite may create or update shared-memory sidecars while reading a WAL.
        """
        store = cls(path)
        await asyncio.to_thread(store._validate_existing)
        return store

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(
            self._path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=5
        )

    @staticmethod
    def _check_schema(db: sqlite3.Connection) -> None:
        objects = db.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
        ).fetchall()
        if (
            len(objects) != len(_SCHEMA)
            or {name: sql for kind, name, sql in objects if kind == "table"} != _SCHEMA
        ):
            raise ValueError("Incompatible JWT blacklist database schema")
        if db.execute(
            "SELECT singleton, schema_version FROM jwt_blacklist_metadata"
        ).fetchall() != [(1, 1)]:
            raise ValueError("Incompatible JWT blacklist database version")

    def _create_new(self) -> None:
        # A pre-existing journal/WAL/SHM can be mistaken for part of a new DB.
        if any(
            os.path.lexists(str(self._path) + suffix)
            for suffix in ("-journal", "-wal", "-shm")
        ):
            raise FileExistsError("SQLite blacklist sidecar already exists")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._path, flags, 0o600)
        os.close(fd)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for sql in _SCHEMA.values():
                    db.execute(sql)
                db.execute("INSERT INTO jwt_blacklist_metadata VALUES (1, 1)")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        with self._path.open("rb") as result:
            os.fsync(result.fileno())
        directory_fd = os.open(
            self._path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _validate_existing(self) -> None:
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            try:
                self._check_schema(db)
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("JWT blacklist database integrity check failed")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    @staticmethod
    def _key(key: str) -> str:
        if type(key) is not str:
            raise ValueError("Invalid JWT blacklist key")
        subject = key[len(_USER_PREFIX) :] if key.startswith(_USER_PREFIX) else ""
        if not _TOKEN_KEY.fullmatch(key) and not (
            1 <= len(subject) <= 255
            and subject == subject.strip()
            and subject.isprintable()
        ):
            raise ValueError("Invalid JWT blacklist key")
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    @staticmethod
    def _now() -> float:
        now = ambient_clock.timestamp()
        if not math.isfinite(now) or now <= 0:
            raise RuntimeError("Invalid JWT blacklist clock")
        return now

    @staticmethod
    def _expires(ttl: float | None) -> float:
        if (
            ttl is None
            or type(ttl) not in (int, float)
            or not math.isfinite(ttl)
            or ttl <= 0
        ):
            raise ValueError("A finite positive TTL is required")
        expires = SQLiteTokenBlacklist._now() + ttl
        if not math.isfinite(expires) or expires <= 0:
            raise ValueError("Invalid expiry")
        return expires

    async def exists(self, key: str) -> bool:
        """Check a JWT blacklist key. Storage failures raise; never return a miss."""
        return await asyncio.to_thread(self._exists, self._key(key))

    def _exists(self, key_hash: str) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            try:
                self._check_schema(db)
                row = db.execute(
                    "SELECT expires_at FROM jwt_blacklist_entries WHERE key_hash = ?",
                    (key_hash,),
                ).fetchone()
                db.execute("COMMIT")
                now = self._now()
                if row is None:
                    return False
                if (
                    type(row[0]) not in (int, float)
                    or not math.isfinite(row[0])
                    or row[0] <= 0
                ):
                    raise ValueError("Invalid JWT blacklist entry")
                return bool(row[0] > now)
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    async def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
        """Record a revocation without ever shortening an existing expiry."""
        if not (value == "1" or type(value) is int):
            raise ValueError("Unsupported JWT blacklist value")
        await asyncio.to_thread(self._write, self._key(key), self._expires(ttl), False)
        return True

    async def claim_token_once(self, key: str, ttl: float) -> bool:
        """Atomically consume a verified refresh-token hash across processes."""
        if type(key) is not str or not _TOKEN_KEY.fullmatch(key):
            raise ValueError("Invalid refresh-token claim key")
        return await asyncio.to_thread(
            self._write, self._key(key), self._expires(ttl), True
        )

    def _write(self, key_hash: str, expires: float, claim: bool) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                self._check_schema(db)
                if claim:
                    # A token that expired while waiting on the lock must not
                    # win a claim and mint a replacement after its expiry.
                    changed = (
                        expires > self._now()
                        and db.execute(
                            "INSERT OR IGNORE INTO jwt_blacklist_entries VALUES (?, ?)",
                            (key_hash, expires),
                        ).rowcount
                        == 1
                    )
                else:
                    prior = db.execute(
                        "SELECT expires_at FROM jwt_blacklist_entries WHERE key_hash = ?",
                        (key_hash,),
                    ).fetchone()
                    if prior is not None and (
                        type(prior[0]) not in (int, float)
                        or not math.isfinite(prior[0])
                        or prior[0] <= 0
                    ):
                        raise ValueError("Invalid JWT blacklist entry")
                    db.execute(
                        "INSERT INTO jwt_blacklist_entries VALUES (?, ?) ON CONFLICT(key_hash) DO UPDATE SET expires_at = MAX(expires_at, excluded.expires_at)",
                        (key_hash, expires),
                    )
                    changed = True
                db.execute("COMMIT")
                return changed
            except BaseException:
                db.execute("ROLLBACK")
                raise
