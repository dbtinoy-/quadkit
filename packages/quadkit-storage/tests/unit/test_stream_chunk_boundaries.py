"""Stream argument checks occur before I/O and cannot silently truncate."""

import pytest

from quadkit.storage.backends.azure import AzureDriver
from quadkit.storage.backends.gcs import GCSDriver
from quadkit.storage.backends.local import LocalDriver
from quadkit.storage.backends.memory import MemoryDriver
from quadkit.storage.backends.s3 import S3Driver


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "driver", [MemoryDriver, LocalDriver, S3Driver, GCSDriver, AzureDriver]
)
@pytest.mark.parametrize("size", [0, -1, True, 1.5, None])
async def test_invalid_chunk_sizes_rejected_before_backend_io(driver, size):
    # No initialization: any attempted backend work fails instead of reaching the assertion.
    instance = object.__new__(driver)
    with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
        await anext(instance.stream("missing", size))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "local"])
async def test_stream_returns_exact_content_and_chunk_boundaries(tmp_path, kind):
    driver = MemoryDriver() if kind == "memory" else LocalDriver(str(tmp_path))
    await driver.upload("item", b"abcdefgh")
    chunks = [chunk async for chunk in driver.stream("item", 3)]
    assert chunks == [b"abc", b"def", b"gh"]
