"""Password-reset tokens must survive a round trip through the SQL store.

`PasswordResetService` persists the token through ``update_user``. A store
whose ``update_user`` silently drops the reset fields makes every recovery
link invalid while ``POST /auth/password/reset/request`` still answers ``202``
— the failure mode is a user who is told a link was sent and can never use it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.unit


class _DB:
    """Just enough of ``DatabaseProviderProtocol`` for the store's own logic.

    Rows are dicts; SQL is not parsed. That keeps this a test of the store's
    column mapping — the part that dropped the reset fields — rather than of
    the dialect it happens to run on.
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.ddl: list[str] = []

    async def execute(self, sql: str, params=None):
        self.ddl.append(sql)
        return _Ok(None)

    async def execute_query(self, sql: str, params=None):
        if "WHERE user_id = ?" in sql or "WHERE email = ?" in sql:
            value = (params or [None])[0]
            column = "user_id" if "user_id = ?" in sql else "email"
            for row in self.rows.values():
                if row.get(column) == value:
                    return _Ok(None, rows=[dict(row)])
            return _Ok(None, rows=[])
        return _Ok(None, rows=[dict(r) for r in self.rows.values()])

    async def execute_update(self, table, payload, where, params):
        target = None
        for row in self.rows.values():
            if row.get("user_id") == (params or [None])[0]:
                target = row
                break
        if target is None:
            return _Ok(0)
        target.update(payload)
        return _Ok(1)

    async def execute_delete(self, table, where, params):
        return _Ok(1)

    async def execute_insert(self, table, payload):
        self.rows[payload["user_id"]] = dict(payload)
        return _Ok(1)


class _Ok:
    """The ``Result``-ish shape the store normalises through."""

    def __init__(self, value, rows=None) -> None:
        self._value = value
        self.rows = rows

    def is_ok(self) -> bool:
        return True

    def is_err(self) -> bool:
        return False

    def unwrap(self):
        return self._value


def _store() -> tuple[object, _DB]:
    from quadkit.auth.storage._sql_store import SQLUserStore

    db = _DB()
    return SQLUserStore(db_provider=db, table_name="users"), db


async def _seed(store) -> object:
    user = await store.create_user(
        name="Reset Round Trip",
        email="reset@example.test",
        hashed_password="x" * 20,
    )
    return user


async def test_update_user_persists_reset_token() -> None:
    store, _ = _store()
    user = await _seed(store)
    expires = datetime.now(UTC) + timedelta(hours=1)

    user.password_reset_token = "tok-abc-123"
    user.password_reset_expires_at = expires
    await store.update_user(user)

    reloaded = await store.get_user_by_id(user.user_id)
    assert reloaded.password_reset_token == "tok-abc-123"
    assert reloaded.password_reset_expires_at == expires


async def test_clearing_the_token_round_trips() -> None:
    """Single-use enforcement relies on being able to null the token out."""
    store, _ = _store()
    user = await _seed(store)
    user.password_reset_token = "tok-abc-123"
    user.password_reset_expires_at = datetime.now(UTC)
    await store.update_user(user)

    reloaded = await store.get_user_by_id(user.user_id)
    reloaded.password_reset_token = None
    reloaded.password_reset_expires_at = None
    await store.update_user(reloaded)

    again = await store.get_user_by_id(user.user_id)
    assert again.password_reset_token is None
    assert again.password_reset_expires_at is None


async def test_schema_declares_the_reset_columns() -> None:
    store, db = _store()
    await store.initialize()

    created = " ".join(db.ddl)
    assert "password_reset_token" in created
    assert "password_reset_expires_at" in created
