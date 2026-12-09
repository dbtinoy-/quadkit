"""Security-focused tests for SessionCookieBackend defaults and fail-closed behavior."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from quadkit.auth.session.cookie_backend import SessionCookieBackend


@dataclass
class _User:
    id: str = "u1"


class _Repo:
    def __init__(self, row=None):
        self.row = row
        self.revoked = []
        self.updated = []

    async def find_active(self, session_id):
        return self.row

    async def update_activity(self, session_id, ts):
        self.updated.append((session_id, ts))

    async def revoke(self, session_id):
        self.revoked.append(session_id)

    async def insert(self, data):
        self.inserted = data


class _Req:
    def __init__(self, cookies=None):
        self.cookies = cookies or {}


class _Resp:
    def __init__(self):
        self.cookie_kwargs = None
        self.deleted = None

    def set_cookie(self, **kwargs):
        self.cookie_kwargs = kwargs

    def delete_cookie(self, **kwargs):
        self.deleted = kwargs


async def _fetch_user(user_id: str):
    if user_id == "u1":
        return _User(id=user_id)
    return None


@pytest.mark.asyncio
async def test_authenticate_missing_cookie_fails_closed():
    backend = SessionCookieBackend(_Repo(row={"user_id": "u1"}), _fetch_user)
    assert await backend.authenticate(_Req()) is None


@pytest.mark.asyncio
async def test_authenticate_unknown_session_fails_closed():
    backend = SessionCookieBackend(_Repo(row=None), _fetch_user)
    assert await backend.authenticate(_Req({"session_id": "nope"})) is None


@pytest.mark.asyncio
async def test_authenticate_unknown_user_fails_closed():
    backend = SessionCookieBackend(_Repo(row={"user_id": "missing"}), _fetch_user)
    assert await backend.authenticate(_Req({"session_id": "s1"})) is None


@pytest.mark.asyncio
async def test_login_sets_secure_cookie_defaults():
    repo = _Repo()
    backend = SessionCookieBackend(repo, _fetch_user)
    resp = _Resp()
    sid = await backend.login(resp, "u1")
    assert sid
    ck = resp.cookie_kwargs
    assert ck["key"] == "session_id"
    assert ck["secure"] is True
    assert ck["httponly"] is True
    assert ck["samesite"] == "lax"
    assert ck["max_age"] == 86400


@pytest.mark.asyncio
async def test_logout_revokes_and_deletes_cookie():
    repo = _Repo()
    backend = SessionCookieBackend(repo, _fetch_user)
    resp = _Resp()
    await backend.logout(_Req({"session_id": "s1"}), resp)
    assert repo.revoked == ["s1"]
    assert resp.deleted == {"key": "session_id"}
