"""Real JWT/service refresh contract and identity lifecycle coverage."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import jwt
from pydantic import SecretStr
import pytest

from quadkit.auth.authn.jwt import JWTTokenManager
from quadkit.auth.authn.security import PasswordPolicy
from quadkit.auth.authn.services import AuthenticationService
from quadkit.auth.services.activity_tracker import AuthActivityTracker
from quadkit.auth.storage import SQLiteTokenBlacklist
from quadkit.auth.storage.token_store import InMemoryUserStore
from quadkit.contracts.auth.exceptions import TokenError
from quadkit.primitives import clock as ambient_clock

KEY = "refresh-service-test-signing-key-long-enough"


@pytest.fixture
def context():
    store = InMemoryUserStore()
    manager = JWTTokenManager(current_key_id="test", keys={"test": SecretStr(KEY)})
    tracker = AuthActivityTracker()
    service = AuthenticationService(
        password_policy=PasswordPolicy(),
        user_store=store,
        token_manager=manager,
        activity_tracker=tracker,
    )
    return store, manager, service, tracker


@pytest.mark.asyncio
async def test_refresh_uses_current_identity_claims(context):
    store, manager, service, tracker = context
    user = await store.create_user(
        name="Original",
        email="old@example.com",
        hashed_password=None,
        roles=["admin"],
        permissions=["write"],
    )
    refresh = manager.create_refresh_token(user)
    await store.update_user(
        user.model_copy(
            update={
                "name": "Current",
                "email": "new@example.com",
                "roles": ["reader"],
                "permissions": ["read"],
            }
        )
    )

    result = await service.refresh_token(refresh)
    assert result.is_ok()
    verified = (await manager.verify_token(result.unwrap().token, "access")).unwrap()
    assert (verified.name, verified.email, verified.roles, verified.permissions) == (
        "Current",
        "new@example.com",
        ["reader"],
        ["read"],
    )
    assert tracker.refresh_summary(10)[1] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["inactive", "deleted", "mismatched"])
async def test_refresh_refuses_non_current_identity_and_consumes_token(context, state):
    store, manager, service, tracker = context
    user = await store.create_user(
        name="User", email="u@example.com", hashed_password=None
    )
    refresh = manager.create_refresh_token(user)
    if state == "inactive":
        await store.update_user(user.model_copy(update={"is_active": False}))
    elif state == "deleted":
        await store.delete_user(user.user_id)
    else:
        store.get_user_by_id = AsyncMock(
            return_value=user.model_copy(update={"user_id": "other"})
        )

    result = await service.refresh_token(refresh)
    assert result.is_err()
    assert isinstance(result.unwrap_err(), TokenError)
    assert (await manager.verify_token(refresh, "refresh")).is_err()
    assert tracker.refresh_summary(10)[1] == 0


@pytest.mark.asyncio
async def test_bad_expired_and_replayed_tokens_are_contract_errors(context):
    store, manager, service, tracker = context
    user = await store.create_user(
        name="User", email="u@example.com", hashed_password=None
    )
    expired = jwt.encode(
        {
            "sub": user.user_id,
            "type": "refresh",
            "exp": datetime.now(UTC) - timedelta(minutes=1),
        },
        KEY,
        algorithm="HS256",
        headers={"kid": "test"},
    )
    untyped = jwt.encode(
        {"sub": user.user_id, "exp": datetime.now(UTC) + timedelta(minutes=5)},
        KEY,
        algorithm="HS256",
        headers={"kid": "test"},
    )
    no_expiry = jwt.encode(
        {"sub": user.user_id, "type": "refresh"},
        KEY,
        algorithm="HS256",
        headers={"kid": "test"},
    )
    no_subject = jwt.encode(
        {"type": "refresh", "exp": datetime.now(UTC) + timedelta(minutes=5)},
        KEY,
        algorithm="HS256",
        headers={"kid": "test"},
    )
    # Untyped external JWTs remain usable on the access path, never as refresh.
    assert (await manager.verify_token(untyped, "access")).is_ok()
    for token in (
        "not-a-jwt",
        expired,
        untyped,
        no_expiry,
        no_subject,
        manager.create_access_token(user),
    ):
        result = await service.refresh_token(token)
        assert result.is_err()
        assert isinstance(result.unwrap_err(), TokenError)

    refresh = manager.create_refresh_token(user)
    assert (await service.refresh_token(refresh)).is_ok()
    replay = await service.refresh_token(refresh)
    assert replay.is_err()
    assert isinstance(replay.unwrap_err(), TokenError)
    assert tracker.refresh_summary(10)[1] == 1


@pytest.mark.asyncio
async def test_denied_inactive_refresh_stays_consumed_across_blacklist_reopen(tmp_path):
    path = tmp_path / "blacklist.sqlite"
    blacklist = await SQLiteTokenBlacklist.create_new(path)
    store = InMemoryUserStore()
    user = await store.create_user(
        name="User", email="u@example.com", hashed_password=None
    )
    first = JWTTokenManager(
        current_key_id="test", keys={"test": SecretStr(KEY)}, cache_service=blacklist
    )
    service = AuthenticationService(PasswordPolicy(), store, first)
    refresh = first.create_refresh_token(user)
    await store.update_user(user.model_copy(update={"is_active": False}))
    assert (await service.refresh_token(refresh)).is_err()

    await store.update_user(user)
    second = JWTTokenManager(
        current_key_id="test",
        keys={"test": SecretStr(KEY)},
        cache_service=await SQLiteTokenBlacklist.open_existing(path),
    )
    assert (
        await AuthenticationService(PasswordPolicy(), store, second).refresh_token(
            refresh
        )
    ).is_err()


@pytest.mark.asyncio
async def test_expiry_during_identity_lookup_does_not_issue_token(context, monkeypatch):
    store, manager, service, tracker = context
    user = await store.create_user(
        name="User", email="u@example.com", hashed_password=None
    )
    refresh = manager.create_refresh_token(user)
    future = datetime.now(UTC) + timedelta(days=manager.refresh_expiration_days + 1)

    async def delayed_lookup(user_id):
        assert user_id == user.user_id
        monkeypatch.setattr(ambient_clock, "now", lambda: future)
        return user

    store.get_user_by_id = AsyncMock(side_effect=delayed_lookup)
    assert (await service.refresh_token(refresh)).is_err()
    assert tracker.refresh_summary(10)[1] == 0


@pytest.mark.asyncio
async def test_lookup_failure_propagates_after_consumption(context):
    store, manager, service, tracker = context
    user = await store.create_user(
        name="User", email="u@example.com", hashed_password=None
    )
    refresh = manager.create_refresh_token(user)
    store.get_user_by_id = AsyncMock(side_effect=OSError("identity store offline"))
    with pytest.raises(OSError, match="identity store offline"):
        await service.refresh_token(refresh)
    assert (await manager.verify_token(refresh, "refresh")).is_err()
    assert tracker.refresh_summary(10)[1] == 0


@pytest.mark.asyncio
async def test_blacklist_failure_propagates_without_looking_up_identity(context):
    store, manager, service, tracker = context
    user = await store.create_user(
        name="User", email="u@example.com", hashed_password=None
    )
    refresh = manager.create_refresh_token(user)
    store.get_user_by_id = AsyncMock(wraps=store.get_user_by_id)
    manager._blacklist_mgr.is_blacklisted = AsyncMock(
        side_effect=RuntimeError("cache offline")
    )
    with pytest.raises(RuntimeError, match="cache offline"):
        await service.refresh_token(refresh)
    store.get_user_by_id.assert_not_awaited()
    assert tracker.refresh_summary(10)[1] == 0
