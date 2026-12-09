"""Safe path-segment validation for local evaluation artifact stores."""

from __future__ import annotations


def validate_storage_segment(value: str) -> str:
    """Validate an untrusted identifier before using it in an artifact path.

    Identifiers are kept intact for backward-compatible artifact names, but
    path separators, drive prefixes, and empty/dot segments are rejected so a
    run id or checkpoint slug cannot escape its configured root.
    """
    if (
        not isinstance(value, str)
        or not value
        or value.rstrip(" .") in {".", ".."}
        or any(separator in value for separator in ("/", "\\", ":", "\x00"))
    ):
        raise ValueError("Invalid evaluation storage identifier")
    return value


__all__ = ["validate_storage_segment"]
