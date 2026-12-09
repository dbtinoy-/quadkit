"""Tests for MCP audit redaction contract helpers."""

from quadkit.ai.mcp._audit import redact_audit_mapping, redact_audit_value


def test_redact_audit_mapping_redacts_sensitive_keys() -> None:
    payload = {
        "tool": "search",
        "authorization": "Bearer super-secret",
        "api_key": "sk-secret",
        "nested": {"password": "hunter2", "safe": "ok"},
        "headers": [{"token": "abc"}, {"name": "x"}],
    }
    redacted = redact_audit_mapping(payload)
    assert redacted["tool"] == "search"
    assert redacted["authorization"] == "[REDACTED]"
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["nested"]["password"] == "[REDACTED]"
    assert redacted["nested"]["safe"] == "ok"
    assert redacted["headers"][0]["token"] == "[REDACTED]"
    assert redacted["headers"][1]["name"] == "x"


def test_redact_audit_value_truncates_long_strings() -> None:
    long = "x" * 300
    redacted = redact_audit_value(long, max_len=32)
    assert isinstance(redacted, str)
    assert redacted.endswith("...[TRUNCATED]")
    assert len(redacted) == 32 + len("...[TRUNCATED]")


def test_redact_audit_value_nonprimitive_uses_type_name() -> None:
    class SecretObj:
        pass

    assert redact_audit_value(SecretObj()) == "<SecretObj>"


def test_redact_audit_mapping_redacts_common_sensitive_key_variants() -> None:
    payload = {
        "access_token": "a",
        "refresh_token": "b",
        "client_secret": "c",
        "private_key": "d",
        "cookie": "e",
        "session_id": "f",
        "credentials": "g",
        "safe_field": "ok",
    }
    redacted = redact_audit_mapping(payload)
    for key in payload:
        if key == "safe_field":
            assert redacted[key] == "ok"
        else:
            assert redacted[key] == "[REDACTED]"


def test_redact_audit_value_handles_nested_structures_and_limits() -> None:
    payload = {"items": [{"token": "secret", "v": i} for i in range(30)]}
    redacted = redact_audit_mapping(payload)
    assert isinstance(redacted["items"], list)
    # list is capped to 20
    assert len(redacted["items"]) == 20
    assert redacted["items"][0]["token"] == "[REDACTED]"


def test_redact_audit_mapping_handles_non_string_keys() -> None:
    # Mapping with non-string key should not crash; key is stringified
    payload = {1: "one", "api_key": "secret"}
    redacted = redact_audit_mapping(payload)
    assert redacted["1"] == "one"
    assert redacted["api_key"] == "[REDACTED]"


def test_redact_audit_mapping_fuzz_like_sensitive_values_never_leak() -> None:
    import random
    import string

    random.seed(0)
    sensitive_keys = [
        "api_key",
        "token",
        "authorization",
        "password",
        "secret",
        "cookie",
    ]
    for _ in range(50):
        key = random.choice(sensitive_keys)
        secret = "".join(
            random.choice(string.ascii_letters + string.digits) for _ in range(24)
        )
        payload = {key: secret, "safe": "ok", "nested": {"session": secret}}
        redacted = redact_audit_mapping(payload)
        dumped = str(redacted)
        assert secret not in dumped
        assert redacted[key] == "[REDACTED]"
        assert redacted["nested"]["session"] == "[REDACTED]"


def test_redact_audit_mapping_truncates_large_nested_strings() -> None:
    payload = {"args": {"prompt": "A" * 500, "metadata": {"note": "B" * 500}}}
    redacted = redact_audit_mapping(payload)
    assert redacted["args"]["prompt"].endswith("...[TRUNCATED]")
    assert redacted["args"]["metadata"]["note"].endswith("...[TRUNCATED]")
