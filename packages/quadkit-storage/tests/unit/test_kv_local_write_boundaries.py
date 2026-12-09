"""Concurrent and interrupted writes to the local KV backend."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

import quadkit.storage.kv.local as local_module
from quadkit.storage.kv.local import LocalStorage


@pytest.mark.asyncio
async def test_concurrent_writers_use_distinct_temporary_files(tmp_path, monkeypatch):
    first, second = LocalStorage(tmp_path), LocalStorage(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    real_open = local_module.aiofiles.open
    paths = []

    @asynccontextmanager
    async def staged_open(path, mode="r", **kwargs):
        async with real_open(path, mode=mode, **kwargs) as stream:
            if mode == "wb":
                paths.append(path)
                if len(paths) == 2:
                    entered.set()
                await release.wait()
            yield stream

    monkeypatch.setattr(local_module.aiofiles, "open", staged_open)
    values = [
        {"writer": "a", "data": "a" * 100000},
        {"writer": "b", "data": "b" * 100000},
    ]
    tasks = [
        asyncio.create_task(store.set("same", value))
        for store, value in zip((first, second), values, strict=True)
    ]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert paths[0] != paths[1]
        assert all(path.exists() for path in paths)
        release.set()
        assert await asyncio.gather(*tasks) == [True, True]
        assert await first.get("same") in values
        assert not list(first._get_ns_dir(None).glob(".quadkit-kv-*.tmp"))
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_writer_does_not_delete_other_writer_or_previous_value(
    tmp_path, monkeypatch
):
    first, second = LocalStorage(tmp_path), LocalStorage(tmp_path)
    assert await first.set("same", "old")
    entered = asyncio.Event()
    release = asyncio.Event()
    real_open = local_module.aiofiles.open
    opened = []

    @asynccontextmanager
    async def staged_open(path, mode="r", **kwargs):
        async with real_open(path, mode=mode, **kwargs) as stream:
            if mode == "wb":
                opened.append(path)
                if len(opened) == 1:
                    entered.set()
                    await release.wait()
            yield stream

    monkeypatch.setattr(local_module.aiofiles, "open", staged_open)
    task = asyncio.create_task(first.set("same", "cancelled"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await second.set("same", "new")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await second.get("same") == "new"
        assert not list(first._get_ns_dir(None).glob(".quadkit-kv-*.tmp"))
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_write_cleans_own_temp_and_preserves_previous_value(
    tmp_path, monkeypatch
):
    store = LocalStorage(tmp_path)
    assert await store.set("key", "old")
    real_open = local_module.aiofiles.open

    @asynccontextmanager
    async def failing_open(path, mode="r", **kwargs):
        if mode == "wb":
            raise OSError("private disk detail")
        async with real_open(path, mode=mode, **kwargs) as stream:
            yield stream

    monkeypatch.setattr(local_module.aiofiles, "open", failing_open)
    assert await store.set("key", "new") is False
    assert await store.get("key") == "old"
    assert not list(store._get_ns_dir(None).glob(".quadkit-kv-*.tmp"))
