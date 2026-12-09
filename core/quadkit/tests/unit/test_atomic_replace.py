"""Portable tests for quadkit._atomic.replace_with_retry."""

from __future__ import annotations

from pathlib import Path

import pytest

from quadkit import _atomic


def test_replace_with_retry_succeeds_first_try(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    target = tmp_path / "target.bin"
    source.write_bytes(b"payload")
    result = _atomic.replace_with_retry(source, target)
    assert result == target
    assert target.read_bytes() == b"payload"
    assert not source.exists()


def test_replace_with_retry_retries_then_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.bin"
    target = tmp_path / "target.bin"
    source.write_text("payload", encoding="utf-8")
    calls = 0
    real_replace = Path.replace

    def flaky_replace(self: Path, dst):
        nonlocal calls
        calls += 1
        if calls < 4:
            raise PermissionError("destination held open without delete-sharing")
        return real_replace(self, dst)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    monkeypatch.setattr(_atomic.time, "sleep", lambda _seconds: None)
    result = _atomic.replace_with_retry(source, target)
    assert calls == 4
    assert result == target
    assert target.read_text(encoding="utf-8") == "payload"


def test_replace_with_retry_reraises_after_exhausting_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.bin"
    target = tmp_path / "target.bin"
    source.write_text("payload", encoding="utf-8")
    calls = 0

    def locked_replace(self: Path, _dst):
        nonlocal calls
        calls += 1
        raise PermissionError("destination held open without delete-sharing")

    monkeypatch.setattr(Path, "replace", locked_replace)
    monkeypatch.setattr(_atomic.time, "sleep", lambda _seconds: None)
    with pytest.raises(PermissionError):
        _atomic.replace_with_retry(source, target, attempts=3)
    assert calls == 3


def test_replace_with_retry_rejects_invalid_attempts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="attempts"):
        _atomic.replace_with_retry(tmp_path / "a", tmp_path / "b", attempts=0)
