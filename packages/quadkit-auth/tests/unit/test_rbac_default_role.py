"""The role a new account gets, and the capabilities it is told it has.

Two defects these guard, both silent:

1. ``auth.rbac.default_role`` was declared in config and never read, so
   registration stamped the literal ``"user"``. An app that wired a ``viewer``
   role with ``is_default`` handed every new account a role no generated guard
   accepts — the account could not read the resource it had been granted.
2. A caller's capabilities live in the RBAC registry, reached through their
   roles. Reporting only the per-user ``permissions`` list hides everything a
   role granted, so a client would hide controls the user may in fact use.
"""

from __future__ import annotations

import pytest

from quadkit.auth.authn.core import User
from quadkit.auth.authz.service import AuthorizationService

pytestmark = pytest.mark.unit


def _user(roles: list[str], permissions: list[str] | None = None) -> User:
    return User(
        user_id="u-1",
        name="Role Probe",
        email="probe@example.test",
        roles=roles,
        permissions=permissions or [],
    )


def _service() -> AuthorizationService:
    return AuthorizationService(permission_cache_ttl=0)


def test_effective_permissions_flattens_inheritance() -> None:
    service = _service()
    service.create_role("viewer", permissions=["article.read"])
    # ``editor`` inherits ``viewer``'s grants in the generated registry.
    service.create_role(
        "editor", permissions=["article.update"], inherits=["viewer"]
    )

    assert service.effective_permissions(_user(["editor"])) == {
        "article.read",
        "article.update",
    }


def test_effective_permissions_include_the_role_itself() -> None:
    service = _service()
    service.add_role_permission("administrator", "article.delete")

    assert service.effective_permissions(_user(["administrator"])) == {
        "article.delete"
    }


def test_effective_permissions_of_an_unknown_role_is_empty() -> None:
    """No registry entry means no implied grant — not a crash, not a wildcard."""
    assert _service().effective_permissions(_user(["unregistered"])) == set()


def test_effective_permissions_accepts_a_principal_mapping() -> None:
    """``request.state.user`` is a mapping; both shapes must read the same."""
    service = _service()
    service.add_role_permission("viewer", "article.read")

    assert service.effective_permissions({"roles": ["viewer"]}) == {"article.read"}


def test_no_roles_means_no_permissions() -> None:
    assert _service().effective_permissions(_user([])) == set()
    assert _service().effective_permissions(None) == set()


async def test_registration_stamps_the_configured_default_role() -> None:
    """The regression itself: the registry role, not the literal ``"user"``."""
    from quadkit.auth.authn.services import AuthenticationService
    from quadkit.auth.authn.jwt import JWTTokenManager
    from quadkit.auth.authn.security import PasswordPolicy
    from quadkit.auth.storage.token_store import InMemoryUserStore
    from pydantic import SecretStr

    store = InMemoryUserStore()
    manager = JWTTokenManager(
        current_key_id="default",
        keys={"default": SecretStr("secret_key_at_least_32_bytes_long_for_tests")},
    )
    service = AuthenticationService(
        password_policy=PasswordPolicy(),
        user_store=store,
        token_manager=manager,
        default_role="viewer",
    )
    from quadkit.auth.authn.schemas.requests import RegisterRequest

    result = await service.register_user(
        RegisterRequest(
            name="Default Role Probe",
            email="default.role@example.test",
            password="Str0ng-Passw0rd!",
            confirm_password="Str0ng-Passw0rd!",
        )
    )
    user = result.unwrap()
    assert user.roles == ["viewer"]
    assert service.registration_role == "viewer"


async def test_registration_keeps_the_legacy_role_without_a_registry() -> None:
    from quadkit.auth.authn.services import AuthenticationService
    from quadkit.auth.authn.jwt import JWTTokenManager
    from quadkit.auth.authn.security import PasswordPolicy
    from quadkit.auth.storage.token_store import InMemoryUserStore
    from pydantic import SecretStr

    store = InMemoryUserStore()
    manager = JWTTokenManager(
        current_key_id="default",
        keys={"default": SecretStr("secret_key_at_least_32_bytes_long_for_tests")},
    )
    service = AuthenticationService(
        password_policy=PasswordPolicy(), user_store=store, token_manager=manager
    )
    assert service.registration_role == "user"
