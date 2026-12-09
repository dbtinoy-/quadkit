"""Local upload streaming and cancellation boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import io
import threading

import pytest

from quadkit.storage.backends.local import LocalDriver
from quadkit.storage.exceptions import StorageError


class CountingStream:
    def __init__(self, content):
        self.stream = io.BytesIO(content)
        self.sizes = []
        self.threads = []

    def read(self, size):
        self.sizes.append(size)
        self.threads.append(threading.get_ident())
        return self.stream.read(min(size, 71))


@pytest.mark.asyncio
async def test_sync_file_stream_reads_in_bounded_chunks_off_event_loop(tmp_path):
    driver = LocalDriver(str(tmp_path))
    content = b"abc" * 100000
    stream = CountingStream(content)
    main_thread = threading.get_ident()
    info = await driver.upload(
        "file", stream, metadata={"checksum": hashlib.sha256(content).hexdigest()}
    )
    assert info.size == len(content)
    assert await driver.download("file") == content
    assert len(stream.sizes) > 1
    assert set(stream.sizes) == {65536}
    assert all(thread != main_thread for thread in stream.threads)


@pytest.mark.asyncio
async def test_text_stream_and_empty_upload(tmp_path):
    driver = LocalDriver(str(tmp_path))
    await driver.upload("text", io.StringIO("hello 🐈"))
    assert await driver.download("text") == "hello 🐈".encode()
    await driver.upload("empty", io.BytesIO())
    assert await driver.download("empty") == b""


@pytest.mark.asyncio
async def test_invalid_stream_preserves_existing_file_and_redacts_error(tmp_path):
    class InvalidStream:
        def read(self, size):
            raise RuntimeError("private data")

    driver = LocalDriver(str(tmp_path))
    await driver.upload("file", b"old")
    with pytest.raises(StorageError, match="Upload failed") as error:
        await driver.upload("file", InvalidStream())
    assert "private data" not in str(error.value)
    assert await driver.download("file") == b"old"
    assert not list(tmp_path.glob(".upload_*.tmp"))


@pytest.mark.asyncio
async def test_oversized_read_is_rejected_before_replace(tmp_path):
    class Nonconforming:
        def read(self, size):
            return b"x" * (size + 1)

    driver = LocalDriver(str(tmp_path))
    await driver.upload("file", b"old")
    with pytest.raises(StorageError, match="Upload failed"):
        await driver.upload("file", Nonconforming())
    assert await driver.download("file") == b"old"
    assert not list(tmp_path.glob(".upload_*.tmp"))


@pytest.mark.asyncio
async def test_cancel_during_blocking_read_cleans_temp_and_preserves_target(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class Blocked:
        def read(self, size):
            entered.set()
            release.wait(5)
            return b"data"

    driver = LocalDriver(str(tmp_path))
    await driver.upload("file", b"old")
    task = asyncio.create_task(driver.upload("file", Blocked()))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await driver.download("file") == b"old"
        assert not list(tmp_path.glob(".upload_*.tmp"))
    finally:
        release.set()
