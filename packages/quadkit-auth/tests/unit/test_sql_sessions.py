"""SQLSessionStore against its declared SQLite schema and provider contract."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path

from cryptography.fernet import Fernet
import pytest

from quadkit.auth.models.session import UserSession
from quadkit.auth.storage.sql_sessions import (
    SQLITE_SESSION_INDEX,
    SQLITE_SESSION_SCHEMA,
    SQLSessionStore,
)
from quadkit.sql.exceptions import DuplicateKeyError, QueryError
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


def _session(
    session_id: str = "fixture-session-id",
    user_id: str = "fixture-user",
) -> UserSession:
    now = datetime.now(UTC)
    return UserSession(
        session_id=session_id,
        user_id=user_id,
        device_id="fixture-device",
        ip_address="192.0.2.10",
        user_agent="fixture-agent",
        geo_location={"country": "ZZ"},
        fingerprint={"screen": "fixture"},
        expires_at=now + timedelta(days=1),
        last_active_at=now,
        created_at=now,
        updated_at=now,
        token_jti="fixture-token-id",
    )


async def _provider(path: str = ":memory:") -> SQLiteProvider:
    provider = SQLiteProvider(path)
    await provider.connect()
    return provider


async def _create_schema(provider: SQLiteProvider) -> None:
    schema = await provider.execute_query(SQLITE_SESSION_SCHEMA)
    index = await provider.execute_query(SQLITE_SESSION_INDEX)
    assert schema.success is True
    assert index.success is True


async def _raw_record(provider: SQLiteProvider, session_id: str) -> dict[str, object]:
    result = await provider.execute_query(
        "SELECT session_hash, user_id, expires_at, is_active, payload "
        "FROM auth_sessions WHERE session_hash = ?",
        [hashlib.sha256(session_id.encode()).hexdigest()],
    )
    assert result.success is True
    assert len(result.rows) == 1
    return result.rows[0]


async def test_schema_is_host_owned_and_sensitive_payload_is_encrypted(
    tmp_path: Path,
) -> None:
    provider = await _provider(str(tmp_path / "sessions.sqlite"))
    key = Fernet.generate_key()
    store = SQLSessionStore(provider, encryption_key=key)
    session = _session()
    try:
        assert await provider.table_exists("auth_sessions") is False
        with pytest.raises(QueryError, match="no such table: auth_sessions"):
            await store.get(session.session_id)

        await _create_schema(provider)
        assert await store.create(session) == session.session_id
        assert await store.get(session.session_id) == session
        assert await store.list_for_user(session.user_id) == [session]

        row = await _raw_record(provider, session.session_id)
        assert row["user_id"] == session.user_id
        encrypted = row["payload"]
        assert isinstance(encrypted, str)
        for sensitive_value in (
            session.session_id,
            session.ip_address,
            session.user_agent,
            session.token_jti,
            "fixture-device",
        ):
            assert sensitive_value not in encrypted
    finally:
        await provider.disconnect()


async def test_session_survives_provider_restart_with_host_owned_key(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "sessions.sqlite")
    key = Fernet.generate_key()
    session = _session()
    first = await _provider(path)
    try:
        await _create_schema(first)
        assert (
            await SQLSessionStore(first, encryption_key=key).create(session)
            == session.session_id
        )
    finally:
        await first.disconnect()

    second = await _provider(path)
    try:
        assert (
            await SQLSessionStore(second, encryption_key=key).get(session.session_id)
            == session
        )
    finally:
        await second.disconnect()


async def test_update_revoke_tombstone_and_id_reuse_are_enforced() -> None:
    provider = await _provider()
    store = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    session = _session()
    try:
        await _create_schema(provider)
        await store.create(session)

        updated_at = datetime.now(UTC) + timedelta(seconds=1)
        await store.update(session.session_id, last_active_at=updated_at)
        updated = await store.get(session.session_id)
        assert updated is not None
        assert updated.last_active_at == updated_at

        assert await store.delete(session.session_id) is True
        assert await store.delete(session.session_id) is False
        assert await store.get(session.session_id) is None
        assert await store.list_for_user(session.user_id) == []
        with pytest.raises(DuplicateKeyError, match="UNIQUE constraint failed"):
            await store.create(session)

        tombstone = await _raw_record(provider, session.session_id)
        assert tombstone["is_active"] == 0
    finally:
        await provider.disconnect()


async def test_stale_update_cannot_resurrect_concurrently_revoked_session(
    tmp_path: Path,
) -> None:
    """A delayed CAS writer cannot overwrite a revocation tombstone."""
    path = str(tmp_path / "concurrent-sessions.sqlite")
    key = Fernet.generate_key()
    first_provider = await _provider(path)
    second_provider = await _provider(path)
    reached_write = asyncio.Event()
    allow_write = asyncio.Event()

    class PausePayloadUpdate:
        def __getattr__(self, name: str) -> object:
            return getattr(first_provider, name)

        async def execute(self, sql: str, params: list[object] | None = None) -> object:
            if sql.startswith("UPDATE auth_sessions SET payload = ?"):
                reached_write.set()
                await allow_write.wait()
            return await first_provider.execute(sql, params)

    session = _session()
    stale_writer = SQLSessionStore(PausePayloadUpdate(), encryption_key=key)
    revoker = SQLSessionStore(second_provider, encryption_key=key)
    try:
        await _create_schema(first_provider)
        await stale_writer.create(session)

        update = asyncio.create_task(
            stale_writer.update(
                session.session_id,
                last_active_at=datetime.now(UTC) + timedelta(seconds=1),
            )
        )
        await asyncio.wait_for(reached_write.wait(), timeout=2)
        assert await revoker.delete(session.session_id) is True
        allow_write.set()
        await asyncio.wait_for(update, timeout=2)

        assert await revoker.get(session.session_id) is None
        assert (await _raw_record(first_provider, session.session_id))["is_active"] == 0
    finally:
        allow_write.set()
        await first_provider.disconnect()
        await second_provider.disconnect()


async def test_delete_all_for_user_keeps_other_users_active() -> None:
    provider = await _provider()
    store = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    first = _session("session-one", "user-one")
    second = _session("session-two", "user-one")
    other = _session("session-other", "user-other")
    try:
        await _create_schema(provider)
        for session in (first, second, other):
            await store.create(session)

        assert await store.delete_all_for_user("user-one") == 2
        assert await store.delete_all_for_user("user-one") == 0
        assert await store.list_for_user("user-one") == []
        assert await store.get(other.session_id) == other
    finally:
        await provider.disconnect()


@pytest.mark.parametrize(
    ("sql", "replacement"),
    [
        (
            "UPDATE auth_sessions SET user_id = ? WHERE session_hash = ?",
            "different-user",
        ),
        (
            "UPDATE auth_sessions SET payload = ? WHERE session_hash = ?",
            "not-a-fernet-token",
        ),
    ],
)
async def test_tampered_encrypted_record_fails_closed(
    sql: str, replacement: str
) -> None:
    provider = await _provider()
    store = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    session = _session()
    try:
        await _create_schema(provider)
        await store.create(session)
        row = await _raw_record(provider, session.session_id)
        changed = await provider.execute(
            sql,
            [replacement, row["session_hash"]],
        )
        assert changed.success is True
        with pytest.raises(
            RuntimeError, match="Session record cannot be authenticated"
        ):
            await store.get(session.session_id)
    finally:
        await provider.disconnect()


async def test_wrong_encryption_key_fails_closed() -> None:
    provider = await _provider()
    writer = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    reader = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    session = _session()
    try:
        await _create_schema(provider)
        await writer.create(session)
        with pytest.raises(
            RuntimeError, match="Session record cannot be authenticated"
        ):
            await reader.get(session.session_id)
    finally:
        await provider.disconnect()


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"user_id": "replacement"}, "identity and device metadata are immutable"),
        ({"device_id": "replacement"}, "identity and device metadata are immutable"),
        ({"is_active": True}, "Session reactivation is forbidden"),
        (
            {"last_active_at": datetime(2030, 1, 1)},
            "timezone-aware expiration",
        ),
    ],
)
async def test_updates_reject_identity_reactivation_and_naive_time(
    updates: dict[str, object], message: str
) -> None:
    provider = await _provider()
    store = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    try:
        await _create_schema(provider)
        with pytest.raises(ValueError, match=message):
            await store.update("fixture-session-id", **updates)
    finally:
        await provider.disconnect()


@pytest.mark.parametrize(
    "session",
    [
        _session("expired").refresh(datetime.now(UTC) - timedelta(seconds=1)),
        UserSession(
            session_id="inactive",
            user_id="fixture-user",
            device_id="fixture-device",
            is_active=False,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ),
    ],
)
async def test_create_rejects_expired_or_inactive_sessions(
    session: UserSession,
) -> None:
    provider = await _provider()
    store = SQLSessionStore(provider, encryption_key=Fernet.generate_key())
    try:
        await _create_schema(provider)
        with pytest.raises(
            ValueError, match="Cannot create an inactive or expired session"
        ):
            await store.create(session)
    finally:
        await provider.disconnect()
