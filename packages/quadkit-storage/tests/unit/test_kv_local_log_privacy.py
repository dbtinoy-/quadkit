"""Storage failure logs must not contain names or exception payloads."""

from unittest.mock import MagicMock

import pytest

import quadkit.storage.kv.local as module
from quadkit.storage.kv.local import LocalStorage


@pytest.mark.asyncio
async def test_local_failure_logs_do_not_expose_identifiers(tmp_path, monkeypatch):
    store = LocalStorage(tmp_path)
    key, namespace = "private-key", "private-tenant"
    await store.set(key, "value", namespace)
    path = store._get_file_path(key, namespace)
    path.write_text("not json")
    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)
    assert await store.get(key, namespace) is None

    def failed_unlink(*args, **kwargs):
        raise OSError("private-error")

    monkeypatch.setattr(module.Path, "unlink", failed_unlink)
    assert await store.delete(key, namespace) is False

    def failed_clear(*args, **kwargs):
        raise OSError("private-error")

    monkeypatch.setattr(module.shutil, "rmtree", failed_clear)
    assert await store.clear(namespace) is False
    calls = repr(log.mock_calls)
    for secret in (key, namespace, "private-error", str(tmp_path)):
        assert secret not in calls
