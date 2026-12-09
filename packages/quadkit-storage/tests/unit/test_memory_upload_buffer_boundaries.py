"""In-memory stream uploads snapshot buffers as they are yielded."""

import pytest

from quadkit.storage.backends.memory import MemoryDriver


@pytest.mark.asyncio
async def test_reused_mutable_stream_buffer_is_copied_immediately():
    async def chunks():
        buffer = bytearray(b"one")
        yield buffer
        buffer[:] = b"two"
        yield memoryview(buffer)
        buffer[:] = b"end"

    driver = MemoryDriver()
    info = await driver.upload("key", chunks())
    assert info.size == 6
    assert await driver.download("key") == b"onetwo"


@pytest.mark.asyncio
async def test_invalid_stream_does_not_replace_existing_object():
    async def chunks():
        yield b"partial"
        yield 5

    driver = MemoryDriver()
    await driver.upload("key", b"original")
    with pytest.raises(ValueError, match="Unsupported stream chunk"):
        await driver.upload("key", chunks())
    assert await driver.download("key") == b"original"
