"""User-level revocation is a watermark on issue time, not a blanket veto.

A password change revokes every session that existed before it. The bug this
guards against: the revocation entry was written as an *expiry* and the check
tested mere *existence* for the whole token lifetime, so every token minted
after the change — including the one the login response just handed back —
was rejected until that window elapsed. Users were locked out of the account
they had just secured.

The contract: a token is revoked when ``iat <= revoked_at``.
"""

from __future__ import annotations

from pydantic import SecretStr
import pytest

from quadkit.auth.authn.blacklist import JWTBlacklist, _issued_at_or_before
from quadkit.primitives import clock as ambient_clock

#: A realistic epoch instant — the ms-vs-seconds heuristic relies on the
#: magnitudes production actually stores.
_T = 1_760_000_000.0


class Cache:
    """Minimal cache backend the blacklist accepts (Result-returning)."""

    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def exists(self, key: str):
        from quadkit.result import Ok

        return Ok(key in self.values)

    async def get(self, key: str):
        from quadkit.result import Ok

        return Ok(self.values.get(key))

    async def set(self, key: str, value, ttl=None):
        from quadkit.result import Ok

        self.values[key] = value
        return Ok(None)


def blacklist(cache=None) -> JWTBlacklist:
    return JWTBlacklist(
        cache=cache,
        algorithm="HS256",
        current_key_id_fn=lambda: "default",
        access_expiration_hours=1.0,
        refresh_expiration_days=7.0,
    )


def token(subject: str, issued_at: float) -> str:
    """A structurally valid JWT with a chosen issue instant (signature unused).

    Mirrors the two claims the real mint path emits: whole-second ``iat`` for
    RFC 7519 consumers and the precise ``_iatf`` revocation ordering uses.
    """
    import jwt

    return jwt.encode(
        {
            "sub": subject,
            "iat": int(issued_at),
            "_iatf": issued_at,
            "exp": int(issued_at) + 3600,
        },
        SecretStr("secret_key_at_least_32_bytes_long_for_tests").get_secret_value(),
        algorithm="HS256",
    )


async def test_token_issued_before_revocation_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: _T)
    mgr = blacklist()
    await mgr.revoke_all_for_user("user-1")

    assert await mgr.is_blacklisted(token("user-1", issued_at=_T - 100)) is True


async def test_token_issued_after_revocation_stays_valid(monkeypatch) -> None:
    """The regression: a post-change login must not be locked out."""
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: _T)
    mgr = blacklist()
    await mgr.revoke_all_for_user("user-1")

    assert await mgr.is_blacklisted(token("user-1", issued_at=_T + 60)) is False


async def test_same_second_token_survives_fractional_watermark(monkeypatch) -> None:
    """``iat`` is whole-second; the watermark is not. Same second means newer."""
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: _T + 0.75)
    mgr = blacklist()
    await mgr.revoke_all_for_user("user-1")

    # Minted before the revocation instant: revoked.
    assert await mgr.is_blacklisted(token("user-1", issued_at=_T - 1.0)) is True
    # Minted 10ms after it, inside the same second: still a live session.
    assert await mgr.is_blacklisted(token("user-1", issued_at=_T + 0.76)) is False


async def test_revocation_is_per_subject(monkeypatch) -> None:
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: _T)
    mgr = blacklist()
    await mgr.revoke_all_for_user("user-1")

    assert await mgr.is_blacklisted(token("user-2", issued_at=_T - 100)) is False


async def test_cache_backed_watermark_reads_the_value(monkeypatch) -> None:
    """The distributed path must compare instants too, not just key presence."""
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: _T)
    cache = Cache()
    mgr = blacklist(cache)
    await mgr.revoke_all_for_user("user-1")

    assert await mgr.is_blacklisted(token("user-1", issued_at=_T - 100)) is True
    assert await mgr.is_blacklisted(token("user-1", issued_at=_T + 60)) is False


@pytest.mark.parametrize("bad", [None, "never", object()])
def test_unreadable_claims_fail_closed(bad: object) -> None:
    assert _issued_at_or_before(bad, _T) is True
    assert _issued_at_or_before(_T - 100, bad) is True


def test_missing_iat_fails_closed() -> None:
    """No ``iat`` means the age is unknowable, so the token cannot be trusted."""
    assert _issued_at_or_before(None, _T) is True
