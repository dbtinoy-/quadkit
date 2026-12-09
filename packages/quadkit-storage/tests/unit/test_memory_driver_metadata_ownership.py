"""Memory object metadata is not a mutable handle into stored data."""

import pytest

from quadkit.storage.backends.memory import MemoryDriver


@pytest.mark.asyncio
async def test_upload_info_and_list_own_metadata_snapshots():
    driver = MemoryDriver()
    source = {"owner": "one", "nested": {"tags": ["a"]}}
    uploaded = await driver.upload("a", b"original", metadata=source)
    source["nested"]["tags"].append("source")
    uploaded.metadata["nested"]["tags"].append("upload")
    info = await driver.info("a")
    assert info.metadata == {"owner": "one", "nested": {"tags": ["a"]}}
    info.metadata["nested"]["tags"].append("info")
    items = [item async for item in driver.list()]
    items[0].metadata["nested"]["tags"].append("list")
    assert (await driver.info("a")).metadata == {
        "owner": "one",
        "nested": {"tags": ["a"]},
    }
    assert await driver.download("a") == b"original"


@pytest.mark.asyncio
async def test_failed_metadata_copy_preserves_old_object():
    class Bad:
        def __deepcopy__(self, memo):
            raise ValueError("cannot copy")

    driver = MemoryDriver()
    await driver.upload("a", b"original", metadata={"owner": "one"})
    with pytest.raises(ValueError, match="cannot copy"):
        await driver.upload("a", b"new", metadata={"bad": Bad()})
    assert await driver.download("a") == b"original"
    assert (await driver.info("a")).metadata == {"owner": "one"}
