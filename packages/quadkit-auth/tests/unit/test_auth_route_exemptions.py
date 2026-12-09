"""Recovery routes must be reachable without a session.

The auth middleware runs *before* routing, so any path missing from its
exclusion list 401s every caller regardless of what the route itself does.
That turns recovery into a catch-22: the endpoint that restores a lost
credential demands the credential that was lost. These are the paths where a
missing exemption disables a documented feature.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "path",
    [
        "/auth/password/reset/request",
        "/auth/password/reset/confirm",
        "/auth/verification/confirm",
        "/auth/refresh",
    ],
)
def test_recovery_paths_are_excluded(path: str) -> None:
    from quadkit.auth.constants import DEFAULT_EXCLUDED_PATHS

    assert path in DEFAULT_EXCLUDED_PATHS


@pytest.mark.parametrize(
    "path",
    [
        "/auth/logout",
        "/auth/logout-all",
        "/auth/me",
        "/auth/sessions",
        "/auth/password/change",
        "/auth/mfa/totp/setup",
        "/auth/mfa/totp/confirm",
        "/auth/mfa/verify",
        "/auth/verification/resend",
    ],
)
def test_session_routes_stay_guarded(path: str) -> None:
    """The counterpart: nothing that acts on a session may be exempt."""
    from quadkit.auth.constants import DEFAULT_EXCLUDED_PATHS

    assert path not in DEFAULT_EXCLUDED_PATHS


def test_constants_are_exported() -> None:
    from quadkit.auth import constants

    for name in (
        "AUTH_PASSWORD_RESET_REQUEST_PATH",
        "AUTH_PASSWORD_RESET_CONFIRM_PATH",
        "AUTH_VERIFICATION_CONFIRM_PATH",
        "AUTH_MFA_VERIFY_PATH",
        "AUTH_REFRESH_PATH",
    ):
        assert name in constants.__all__
