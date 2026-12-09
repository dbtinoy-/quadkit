"""Tests for quadkit.plugins.state — boot-readable disabled-plugin file mirror."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from quadkit.plugins.state import load_disabled, save_disabled


def test_load_disabled_missing_file_returns_empty_set(tmp_path: Path) -> None:
    path = tmp_path / "plugins.json"
    assert load_disabled(path) == set()


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "plugins.json"
    save_disabled({"relay-gateway", "other-plugin"}, path)
    assert load_disabled(path) == {"relay-gateway", "other-plugin"}


def test_save_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "plugins.json"
    save_disabled({"x"}, path)
    assert path.exists()


def test_load_disabled_malformed_json_returns_empty_set(tmp_path: Path) -> None:
    path = tmp_path / "plugins.json"
    path.write_text("not json{{{")
    assert load_disabled(path) == set()


def test_save_disabled_writes_sorted_list(tmp_path: Path) -> None:
    path = tmp_path / "plugins.json"
    save_disabled({"zeta", "alpha"}, path)
    data = json.loads(path.read_text())
    assert data == {"version": 1, "disabled": ["alpha", "zeta"]}


def test_load_disabled_uses_env_var_when_no_path_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "env-plugins.json"
    save_disabled({"from-env"}, path)
    monkeypatch.setenv("QUADKIT_PLUGINS_STATE_PATH", str(path))
    assert load_disabled() == {"from-env"}


class _OsNamespace:
    """Delegate every attribute to the real os module, except ``name``."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._real = os

    def __getattr__(self, item: str):
        return getattr(self._real, item)


class _RecordingMsvcrt:
    LK_NBLCK = 1
    LK_UNLCK = 0

    def __init__(self) -> None:
        self.events: list[tuple[int, int]] = []
        self.held = False

    def locking(self, descriptor: int, mode: int, nbytes: int) -> None:
        self.events.append((mode, nbytes))
        self.held = mode == self.LK_NBLCK


def test_nt_lock_path_locks_one_byte_and_unlocks(tmp_path: Path, monkeypatch) -> None:
    """Simulated Windows locking: one NUL byte is seeded, 1-byte lock is taken and released."""
    import quadkit.plugins.state as state_module

    fake = _RecordingMsvcrt()
    monkeypatch.setattr(state_module, "os", _OsNamespace("nt"))
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(state_module.time, "sleep", lambda _s: None)

    path = tmp_path / "plugins.json"
    state_module.save_disabled({"relay-gateway"}, path)
    assert load_disabled(path) == {"relay-gateway"}

    lock_path = path.parent / "plugins.json.lock"
    assert lock_path.read_bytes() == b"\0"
    lock_modes = [mode for mode, _ in fake.events]
    assert lock_modes[0] == fake.LK_NBLCK
    assert lock_modes[-1] == fake.LK_UNLCK
