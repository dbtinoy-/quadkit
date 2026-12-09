"""Health probes and stale expired reads must not destroy user data."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

import quadkit.storage.kv.local as module
from quadkit.storage.kv.local import LocalStorage


@pytest.mark.asyncio
async def test_health_preserves_existing_probe_file(tmp_path):
    store = LocalStorage(tmp_path)
    await store.connect()
    probe = tmp_path / ".health_probe"
    probe.write_text("user data")
    await store.health_check()
    assert probe.read_text() == "user data"
    assert not list(tmp_path.glob(".health-probe-*"))


@pytest.mark.asyncio
async def test_expired_read_does_not_delete_concurrent_replacement(
    tmp_path, monkeypatch
):
    store = LocalStorage(tmp_path)
    await store.set("key", "old")
    path = store._get_file_path("key", None)
    path.write_text(
        module.json.dumps(
            {
                "value": "old",
                "__expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
            }
        ).decode()
    )
    real_open = module.aiofiles.open
    read = asyncio.Event()
    resume = asyncio.Event()

    @asynccontextmanager
    async def paused_open(path, mode="r", **kwargs):
        async with real_open(path, mode=mode, **kwargs) as stream:
            if mode == "r":

                class Reader:
                    async def read(self):
                        content = await stream.read()
                        read.set()
                        await resume.wait()
                        return content

                yield Reader()
            else:
                yield stream

    monkeypatch.setattr(module.aiofiles, "open", paused_open)
    task = asyncio.create_task(store.get("key"))
    try:
        await asyncio.wait_for(read.wait(), 5)
        assert await store.set("key", "new")
        resume.set()
        assert await task is None
        assert await store.get("key") == "new"
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
