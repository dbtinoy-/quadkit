"""Flow tokens must never appear in public user representations.

Regression: reset/verification tokens were assigned as undeclared
attributes, and ``model_dump`` sweeps public extras into its output — so
``to_public_dict()`` leaked bearer tokens. The fields are now declared
with ``exclude=True``; these tests pin the redaction across dump paths.
"""

from __future__ import annotations

from datetime import UTC, datetime

from quadkit.auth.models.user import User


def _user_with_tokens() -> User:
    """Build a user carrying both pending flow tokens."""
    user = User(user_id="u1", email="e@example.com", name="n")
    user.password_reset_token = "RESET-SECRET"
    user.password_reset_expires_at = datetime.now(UTC)
    user.verification_token = "VERIFY-SECRET"
    user.verification_expires_at = datetime.now(UTC)
    return user


def test_public_dict_excludes_flow_tokens() -> None:
    """Bearer tokens are absent from the public representation."""
    pub = _user_with_tokens().to_public_dict()
    assert "password_reset_token" not in pub
    assert "password_reset_expires_at" not in pub
    assert "verification_token" not in pub
    assert "verification_expires_at" not in pub
    assert "RESET-SECRET" not in str(pub)
    assert "VERIFY-SECRET" not in str(pub)


def test_model_dump_excludes_flow_tokens() -> None:
    """Bearer tokens are absent from model_dump in both modes."""
    user = _user_with_tokens()
    for dumped in (user.model_dump(), user.model_dump(mode="json")):
        assert "password_reset_token" not in dumped
        assert "verification_token" not in dumped
        assert "RESET-SECRET" not in str(dumped)
        assert "VERIFY-SECRET" not in str(dumped)


def test_model_dump_json_excludes_flow_tokens() -> None:
    """Bearer tokens are absent from the JSON serialization."""
    payload = _user_with_tokens().model_dump_json()
    assert "RESET-SECRET" not in payload
    assert "VERIFY-SECRET" not in payload
    assert "password_reset_token" not in payload
    assert "verification_token" not in payload


def test_token_fields_still_readable_on_model() -> None:
    """Exclusion is dump-only; services can still read the attributes."""
    user = _user_with_tokens()
    assert user.password_reset_token == "RESET-SECRET"
    assert user.verification_token == "VERIFY-SECRET"
    assert user.password_reset_expires_at is not None
    assert user.verification_expires_at is not None


def test_token_fields_default_to_none() -> None:
    """Fresh users carry no tokens."""
    user = User(user_id="u1", email="e@example.com")
    assert user.password_reset_token is None
    assert user.password_reset_expires_at is None
    assert user.verification_token is None
    assert user.verification_expires_at is None
