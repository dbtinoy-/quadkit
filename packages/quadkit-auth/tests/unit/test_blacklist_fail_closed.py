"""Revocation lookup errors and late cache attachment must not revive JWTs."""

from typing import Any

from pydantic import SecretStr
import pytest

from quadkit.auth.authn.core import User
from quadkit.auth.authn.jwt import JWTTokenManager
from quadkit.auth.di.sub_providers.authentication_provider import (
    _resolve_default_cache_sync,
)
from quadkit.auth.exceptions import TokenBlacklistedError
from quadkit.result import Err, Ok


class Cache:
    def __init__(self):
        self.values = {}
        self.responses = []

    async def exists(self, key):
        if self.responses:
            return self.responses.pop(0)
        return Ok(key in self.values)

    async def set(self, key, value, ttl=None):
        self.values[key] = value
        return Ok(None)


def manager(cache=None):
    return JWTTokenManager(
        current_key_id="default",
        keys={"default": SecretStr("secret_key_at_least_32_bytes_long_for_tests")},
        cache_service=cache,
    )


def token_for(mgr, subject="user-1"):
    return mgr.create_access_token(
        User(user_id=subject, name=subject, email="x@example.test")
    )


@pytest.mark.parametrize(
    "bad", [Err(RuntimeError("unavailable")), None, Ok(None), Ok(0), Ok(""), 0, "false"]
)
@pytest.mark.parametrize("position", [0, 1])
async def test_cache_error_or_malformed_exists_result_rejects_token(bad, position):
    cache = Cache()
    cache.responses = ([Ok(False)] if position else []) + [bad]
    mgr = manager(cache)
    result = await mgr.verify_token(token_for(mgr))
    assert result.is_err()
    assert isinstance(result.unwrap_err(), TokenBlacklistedError)


async def test_authenticator_rejects_bearer_when_cache_reports_error():
    from starlette.requests import Request

    from quadkit.auth.web.middleware.jwt_authenticator import JwtAuthenticator

    cache = Cache()
    cache.responses = [Err(RuntimeError("cache unavailable"))]
    mgr = manager(cache)
    token = token_for(mgr)

    class Provider:
        delegation_manager = None

        async def verify_token(self, value):
            return await mgr.verify_token(value)

        async def get_user(self, _subject):
            raise AssertionError("a failed revocation check must not resolve a user")

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )
    assert await JwtAuthenticator(Provider()).authenticate(request) is None


async def test_normal_cache_results_and_revocation():
    cache = Cache()
    mgr = manager(cache)
    token = token_for(mgr)
    assert (await mgr.verify_token(token)).is_ok()
    assert (await mgr.logout(token)).is_ok()
    assert (await mgr.verify_token(token)).is_err()
    other = token_for(mgr, "user-2")
    assert (await mgr.verify_token(other)).is_ok()
    assert (await mgr.logout_all_user_tokens("user-2")).is_ok()
    assert (await mgr.verify_token(other)).is_err()


@pytest.mark.parametrize("async_resolver", [False, True])
async def test_failing_resolver_denies_verification_and_never_acks_fallback(
    async_resolver,
):
    mgr = manager()
    token = token_for(mgr)

    def sync_fail():
        raise RuntimeError("private backend details")

    async def async_fail():
        raise RuntimeError("private backend details")

    mgr.set_blacklist_resolver(async_fail if async_resolver else sync_fail)
    assert (await mgr.verify_token(token)).is_err()
    with pytest.raises(RuntimeError, match="Blacklist cache resolution failed"):
        await mgr.logout(token)
    with pytest.raises(RuntimeError, match="Blacklist cache resolution failed"):
        await mgr.logout_all_user_tokens("user-1")
    assert not mgr._blacklist_mgr._fallback
    assert not mgr._blacklist_mgr._fallback_users


async def test_late_cache_does_not_revive_local_revocations():
    cache = Cache()
    mgr = manager()
    ready = False
    mgr.set_blacklist_resolver(lambda: cache if ready else None)
    first, user_block, other = (
        token_for(mgr),
        token_for(mgr, "user-2"),
        token_for(mgr, "user-3"),
    )
    assert (await mgr.logout(first)).is_ok()
    assert (await mgr.logout_all_user_tokens("user-2")).is_ok()
    ready = True
    assert (await mgr.verify_token(first)).is_err()
    assert (await mgr.verify_token(user_block)).is_err()
    assert (await mgr.verify_token(other)).is_ok()
    assert mgr._blacklist_mgr._cache is cache
    # These fallback revocations have not been persisted to the cache and are
    # still unavailable to a second process/manager.
    second = manager(cache)
    assert (await second.verify_token(first)).is_ok()
    assert (await second.verify_token(user_block)).is_ok()


async def test_falsey_cache_is_not_treated_as_absent():
    class FalseyCache(Cache):
        def __bool__(self):
            return False

    cache = FalseyCache()
    mgr = manager(cache)
    token = token_for(mgr)
    assert (await mgr.logout(token)).is_ok()
    assert cache.values
    assert (await mgr.verify_token(token)).is_err()


async def test_real_container_absent_and_failed_cache_construction():
    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.di.container import Container

    container = Container()
    assert await _resolve_default_cache_sync(container) is None

    def fail(*_args):
        raise RuntimeError("configured backend failed")

    container.singleton(CacheBackendProtocol, factory=fail)
    mgr = manager()
    mgr.set_blacklist_resolver(lambda: _resolve_default_cache_sync(container))
    token = token_for(mgr)
    assert (await mgr.verify_token(token)).is_err()
    with pytest.raises(RuntimeError, match="Blacklist cache resolution failed"):
        await mgr.logout(token)


async def test_optional_container_resolution_distinguishes_absence_and_failure():
    class Container:
        def __init__(self, result: Any):
            self.result = result

        async def resolve_optional(self, protocol):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    assert await _resolve_default_cache_sync(Container(None)) is None
    cache = Cache()
    assert await _resolve_default_cache_sync(Container(cache)) is cache
    with pytest.raises(RuntimeError, match="broken"):
        await _resolve_default_cache_sync(Container(RuntimeError("broken")))
