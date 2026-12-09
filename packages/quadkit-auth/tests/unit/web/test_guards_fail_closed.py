"""Fail-closed behavior tests for auth guards."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from quadkit.auth.web.guards import AuthGuard, PermissionGuard, RoleGuard


class _Ctx:
    def __init__(self, user=None, request_user_id=None):
        self.user = user
        self.request_context_user_id = request_user_id
        self.request = SimpleNamespace()


@pytest.mark.asyncio
async def test_auth_guard_fails_closed_without_user() -> None:
    guard = AuthGuard()
    assert await guard.can_activate(_Ctx(user=None, request_user_id=None)) is False


@pytest.mark.asyncio
async def test_auth_guard_allows_authenticated_user() -> None:
    guard = AuthGuard()
    assert await guard.can_activate(_Ctx(user=SimpleNamespace(user_id="u1"))) is True


@pytest.mark.asyncio
async def test_role_guard_fails_closed_without_user() -> None:
    guard = RoleGuard(["admin"])
    assert await guard.can_activate(_Ctx(user=None)) is False


@pytest.mark.asyncio
async def test_role_guard_fails_closed_without_required_role() -> None:
    user = SimpleNamespace(has_role=lambda role: role == "user")
    guard = RoleGuard(["admin"])
    assert await guard.can_activate(_Ctx(user=user)) is False


@pytest.mark.asyncio
async def test_permission_guard_fails_closed_without_user() -> None:
    guard = PermissionGuard(["users:read"])
    assert await guard.can_activate(_Ctx(user=None)) is False


@pytest.mark.asyncio
async def test_permission_guard_fails_closed_without_permissions_declared() -> None:
    guard = PermissionGuard([])
    assert await guard.can_activate(_Ctx(user=SimpleNamespace())) is False
