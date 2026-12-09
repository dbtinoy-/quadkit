"""Tests for CLI user-output secret scrubbing (docs/SECURITY.md policy)."""

from __future__ import annotations

from quadkit.cli.lib.redact import scrub_text


def test_dsn_password_redacted() -> None:
    out = scrub_text("connection failed: postgres://admin:s3cret@db:5432/app")
    assert "s3cret" not in out
    assert "postgres://admin:<redacted>@db:5432/app" in out


def test_secret_assignments_redacted() -> None:
    for raw in (
        "password=hunter2",
        "password: hunter2",
        "token='abc123'",
        'api_key="XYZ"',
        "client_secret: topsecret",
        "PWD=hunter2",
    ):
        out = scrub_text(f"boom {raw} end")
        assert "<redacted>" in out, raw
        assert "hunter2" not in out and "abc123" not in out
        assert "XYZ" not in out and "topsecret" not in out


def test_bearer_token_redacted() -> None:
    out = scrub_text("upstream said: Bearer eyJhbGciOiJIUzI1NiJ9.payload")
    assert "eyJhbGci" not in out
    assert "Bearer <redacted>" in out


def test_benign_text_passes_through() -> None:
    raw = "Failed to open '/var/app/application.yaml': [Errno 2] No such file"
    assert scrub_text(raw) == raw
    raw = "connection refused on db.internal:5432 after 3 retries"
    assert scrub_text(raw) == raw
    raw = "passwords must be at least 12 chars"  # no value, no match
    assert scrub_text(raw) == raw
