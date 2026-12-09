"""The authenticated user in request state must answer to attributes.

Handlers, guards and the generated controllers are written against the
``AuthenticatedUser`` contract — ``request.state.user.user_id``,
``.roles``, ``.is_superuser``. The middleware normalises whatever an
authenticator returns and used to store a plain dict, so every handler using
the documented attribute form raised AttributeError on an *authenticated*
request (a 500, not a 401). These tests pin both access styles.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.web.middleware.auth import AuthenticatedPrincipal, _normalise_user


class _UserWithModelDump:
    """Shaped like the auth package's ``User`` (model_dump + attrs)."""

    def model_dump(self) -> dict[str, Any]:
        return {
            "user_id": "u-1",
            "email": "a@example.com",
            "roles": ["administrator"],
            "is_superuser": False,
        }


def test_a_dumped_model_becomes_an_attribute_principal() -> None:
    principal = _normalise_user(_UserWithModelDump())

    assert principal is not None
    # Attribute form: what handlers and guards are written against.
    assert principal.user_id == "u-1"
    assert principal.roles == ["administrator"]
    assert principal.is_superuser is False
    # Mapping form: still works, so JSON responses and dict callers keep working.
    assert principal["user_id"] == "u-1"
    assert principal.get("roles") == ["administrator"]
    assert dict(principal)["email"] == "a@example.com"


def test_an_already_mapping_user_is_wrapped_too() -> None:
    principal = _normalise_user({"user_id": "u-2", "roles": ["user"]})

    assert isinstance(principal, AuthenticatedPrincipal)
    assert principal.user_id == "u-2"


def test_a_missing_attribute_raises_attribute_error_not_key_error() -> None:
    principal = _normalise_user({"user_id": "u-3"})

    assert principal is not None
    with pytest.raises(AttributeError):
        _ = principal.permissions
    # Optional reads use getattr() with a default instead of raising.
    assert principal.getattr("permissions", []) == []


@pytest.mark.parametrize("empty", [None, {}, False])
def test_an_empty_identity_is_still_rejected(empty: object) -> None:
    """An empty object cannot identify a principal, so it must stay None."""
    assert _normalise_user(empty) is None
