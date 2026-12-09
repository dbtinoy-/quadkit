"""Regression tests for LLM exception redaction/sanitization contract."""

from __future__ import annotations

from quadkit.ai.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
    sanitize_llm_error,
)


def _assert_no_secret_leak(sanitized: LLMError, secret: str) -> None:
    rendered = " ".join(
        [
            str(sanitized),
            repr(sanitized),
            sanitized.message,
            str(sanitized.details),
            str(getattr(sanitized, "hint", "")),
            str(getattr(sanitized, "cause", "")),
            str(sanitized.args),
        ]
    )
    assert secret not in rendered
    assert sanitized.__cause__ is None
    assert sanitized.__context__ is None
    assert sanitized.__suppress_context__ is True


def test_sanitize_unknown_exception_redacts_message_and_details() -> None:
    secret = "sk-live-SECRET"
    exc = RuntimeError(f"provider failed: {secret}")

    sanitized = sanitize_llm_error(exc)

    assert isinstance(sanitized, LLMError)
    assert sanitized.message == "LLM provider request failed"
    assert sanitized.details == {"error_type": "RuntimeError"}
    _assert_no_secret_leak(sanitized, secret)


def test_sanitize_auth_error_preserves_type_but_redacts_secret() -> None:
    secret = "sk-test-auth-secret"
    err = LLMAuthenticationError(
        f"invalid key {secret}",
        details={"api_key": secret},
        cause=ValueError(secret),
        hint=f"rotate {secret}",
    )

    sanitized = sanitize_llm_error(err)

    assert isinstance(sanitized, LLMAuthenticationError)
    assert sanitized.message == "LLM provider authentication failed"
    assert sanitized.details == {"error_type": "LLMAuthenticationError"}
    _assert_no_secret_leak(sanitized, secret)


def test_sanitize_rate_limit_preserves_type_and_redacts() -> None:
    secret = "token-abc123"
    err = LLMRateLimitError(f"rate limit for {secret}", details={"token": secret})

    sanitized = sanitize_llm_error(err)

    assert isinstance(sanitized, LLMRateLimitError)
    assert sanitized.message == "LLM provider rate limit exceeded"
    assert sanitized.details == {"error_type": "LLMRateLimitError"}
    _assert_no_secret_leak(sanitized, secret)


def test_sanitize_timeout_preserves_type_and_redacts() -> None:
    secret = "Authorization: Bearer supersecret"
    err = LLMTimeoutError(f"timeout {secret}", details={"header": secret})

    sanitized = sanitize_llm_error(err)

    assert isinstance(sanitized, LLMTimeoutError)
    assert sanitized.message == "LLM provider request timed out"
    assert sanitized.details == {"error_type": "LLMTimeoutError"}
    _assert_no_secret_leak(sanitized, secret)
