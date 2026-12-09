"""Memory cache error and constructor ownership boundaries."""

from unittest.mock import AsyncMock, MagicMock

import pytest

import quadkit.cache.backends.memory.backend as module
from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.cache.backends.memory_secrets import MemorySecretStore


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "method"),
    [
        ("get", "get"),
        ("set", "set"),
        ("delete", "delete"),
        ("exists", "exists"),
        ("clear", "clear"),
        ("get_many", "get_bulk"),
        ("set_many", "set"),
        ("delete_many", "delete"),
        ("delete_pattern", "delete"),
    ],
)
async def test_failures_redact_private_keys_and_exception_text(
    operation, method, monkeypatch
):
    backend = MemoryCacheBackend()
    private = "private-tenant-token"
    if operation == "delete_pattern":
        assert (await backend.set(private, "v")).is_ok()
    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)
    monkeypatch.setattr(
        backend._store, method, AsyncMock(side_effect=RuntimeError("private-payload"))
    )
    calls = {
        "get": lambda: backend.get(private),
        "set": lambda: backend.set(private, "v"),
        "delete": lambda: backend.delete(private),
        "exists": lambda: backend.exists(private),
        "clear": backend.clear,
        "get_many": lambda: backend.get_many([private]),
        "set_many": lambda: backend.set_many({private: "v"}),
        "delete_many": lambda: backend.delete_many([private]),
        "delete_pattern": lambda: backend.delete_pattern(private),
    }
    result = await calls[operation]()
    assert result.is_err()
    combined = str(result.unwrap_err()) + repr(log.mock_calls)
    assert private not in combined
    assert "private-payload" not in combined
    assert "RuntimeError" in combined


@pytest.mark.asyncio
async def test_initial_secrets_are_owned_by_store():
    source = {"key": "original"}
    store = MemorySecretStore(source)
    source["key"] = "changed outside"
    assert await store.get_secret("key") == "original"
    await store.delete_secret("key")
    assert source == {"key": "changed outside"}
