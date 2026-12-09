"""A failed metadata write must not remove a later writer's content."""

import asyncio
from unittest.mock import MagicMock

import pytest

import quadkit.storage.backends.local as module
from quadkit.storage.backends.local import LocalDriver
from quadkit.storage.exceptions import StorageError


@pytest.mark.asyncio
async def test_failed_metadata_write_preserves_concurrent_replacement(
    tmp_path, monkeypatch
):
    first, second = LocalDriver(str(tmp_path)), LocalDriver(str(tmp_path))
    entered, resume = asyncio.Event(), asyncio.Event()
    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)

    async def delayed_failure(*args, **kwargs):
        entered.set()
        await resume.wait()
        raise OSError("private failure")

    monkeypatch.setattr(first, "_write_metadata", delayed_failure)
    task = asyncio.create_task(first.upload("private-tenant/private-file", b"first"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await second.upload("private-tenant/private-file", b"second")
        resume.set()
        with pytest.raises(StorageError):
            await task
        assert await second.download("private-tenant/private-file") == b"second"
        assert "private-tenant" not in repr(log.mock_calls)
        assert "private-file" not in repr(log.mock_calls)
        assert "private failure" not in repr(log.mock_calls)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_metadata_corruption_log_does_not_include_path(tmp_path, monkeypatch):
    driver = LocalDriver(str(tmp_path))
    await driver.upload("private-tenant/private-file", b"value")
    full = driver._get_full_path("private-tenant/private-file")
    driver._metadata_path(full).write_text("{invalid private content")
    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)
    assert await driver._read_metadata(full) is None
    assert "private" not in repr(log.mock_calls)
