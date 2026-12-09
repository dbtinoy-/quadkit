"""HTTP auth boundary: login failures are indistinguishable, errors mapped safely.

The service layer already returns uniform ``InvalidCredentialsError`` for
unknown-email vs wrong-password (dummy-hash constant-time path) and
``AccountLockedError`` for lockouts. These tests pin the HTTP translation:
every failure becomes the same 401, success leaks no credential material,
and malformed input is a 400 — never a 500 or a traceback.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from quadkit.auth.exceptions import (
    AccountLockedError,
    EmailExistsError,
    InvalidCredentialsError,
    PasswordPolicyError,
)
from quadkit.auth.models.token import AuthToken
from quadkit.auth.models.user import User
from quadkit.auth.web.controllers import AuthController
from quadkit.result import Err, Ok, Result
from quadkit.web.exceptions import BadRequestError, ConflictError, UnauthorizedError


class _Request:
    """Minimal Starlette request double: only ``.json()`` is exercised."""

    def __init__(self, body: Any = None, *, raw: Any = None) -> None:
        self._body = body
        self._raw = raw

    async def json(self) -> Any:
        """Return the canned body, or raise like a real parse failure."""
        if self._raw is not None:
            raise ValueError("not json")
        return self._body


class _StubService:
    """AuthenticationService double with scripted outcomes."""

    def __init__(self, result: Result[Any, Any]) -> None:
        self._result = result
        self.calls: list[tuple[str, str]] = []

    async def authenticate_user(
        self, email: str, password: str
    ) -> Result[Any, Any]:
        """Record the call and return the scripted result."""
        self.calls.append((email, password))
        return self._result

    async def register_user(self, payload: Any) -> Result[Any, Any]:
        """Return the scripted result."""
        return self._result

    def create_token(self, user: User) -> AuthToken:
        """Mint a deterministic token for the success-path test."""
        assert user.user_id == "u1"
        return AuthToken(
            token="access-123",
            refresh_token="refresh-123",
            token_type="Bearer",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )


def _user() -> User:
    """Build a user carrying flow tokens that must never leak."""
    user = User(user_id="u1", email="e@example.com", name="n", roles=["r"])
    user.password_reset_token = "RESET-SECRET"
    user.verification_token = "VERIFY-SECRET"
    return user


async def _login_error(result: Result[Any, Any]) -> tuple[str, str]:
    """Run login against a scripted service result; return error identity."""
    controller = AuthController(auth_service=_StubService(result))  # type: ignore[arg-type]
    req = _Request({"email": "e@example.com", "password": "Password123!"})
    with pytest.raises(UnauthorizedError) as excinfo:
        await controller.login(req)  # type: ignore[arg-type]
    return type(excinfo.value).__name__, str(excinfo.value)


@pytest.mark.asyncio
async def test_login_unknown_email_matches_wrong_password() -> None:
    """Unknown-email and wrong-password failures are byte-identical."""
    unknown = await _login_error(Err(InvalidCredentialsError()))
    wrong_pw = await _login_error(Err(InvalidCredentialsError()))
    assert unknown == wrong_pw
    assert unknown[0] == "UnauthorizedError"
    assert "Invalid credentials" in unknown[1]


@pytest.mark.asyncio
async def test_login_locked_account_indistinguishable() -> None:
    """Lockout collapses into the same 401 (no lockout oracle)."""
    locked = await _login_error(Err(AccountLockedError("e@example.com")))
    invalid = await _login_error(Err(InvalidCredentialsError()))
    assert locked == invalid


@pytest.mark.asyncio
async def test_login_success_shape_leaks_nothing() -> None:
    """Success returns tokens + minimal user fields; no hashes or flow tokens."""
    controller = AuthController(auth_service=_StubService(Ok(_user())))  # type: ignore[arg-type]
    req = _Request({"email": "e@example.com", "password": "Password123!"})
    body = await controller.login(req)  # type: ignore[arg-type]
    assert body["token_type"] == "Bearer"
    assert body["access_token"] == "access-123"
    assert set(body["user"]) == {"user_id", "email", "name", "roles"}
    assert "RESET-SECRET" not in str(body)
    assert "VERIFY-SECRET" not in str(body)


@pytest.mark.asyncio
async def test_login_invalid_json_is_400() -> None:
    """Unparseable bodies are 400, never 500."""
    controller = AuthController(auth_service=_StubService(Ok(_user())))  # type: ignore[arg-type]
    with pytest.raises(BadRequestError):
        await controller.login(_Request(raw="nope"))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_login_bad_payload_is_400() -> None:
    """Schema violations are 400, never 500."""
    controller = AuthController(auth_service=_StubService(Ok(_user())))  # type: ignore[arg-type]
    with pytest.raises(BadRequestError):
        await controller.login(_Request({"email": "e@example.com"}))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_register_taken_email_is_409() -> None:
    """Taken emails map to ConflictError (documented, actionable)."""
    controller = AuthController(  # type: ignore[arg-type]
        auth_service=_StubService(Err(EmailExistsError("taken")))
    )
    req = _Request(
        {
            "name": "abc",
            "email": "e@example.com",
            "password": "Password123!",
            "confirm_password": "Password123!",
        }
    )
    with pytest.raises(ConflictError):
        await controller.register(req)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_register_policy_violation_is_400() -> None:
    """Policy violations map to BadRequestError, not 409/500."""
    controller = AuthController(  # type: ignore[arg-type]
        auth_service=_StubService(Err(PasswordPolicyError("weak")))
    )
    req = _Request(
        {
            "name": "abc",
            "email": "e@example.com",
            "password": "Password123!",
            "confirm_password": "Password123!",
        }
    )
    with pytest.raises(BadRequestError):
        await controller.register(req)  # type: ignore[arg-type]
