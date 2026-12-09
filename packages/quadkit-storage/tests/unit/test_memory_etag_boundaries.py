"""Memory object etags identify stored bytes across all views."""

from __future__ import annotations

from hashlib import sha256

import pytest

from quadkit.storage.backends.memory import MemoryDriver


@pytest.mark.asyncio
async def test_etag_is_stable_sha256_for_upload_info_and_listing():
    driver = MemoryDriver()
    payload = b"some immutable bytes"
    expected = f'"{sha256(payload).hexdigest()}"'
    created = await driver.upload("x", payload)
    assert created.etag == expected
    assert (await driver.info("x")).etag == expected
    assert [entry.etag async for entry in driver.list()] == [expected]
    assert (await driver.upload("other", payload)).etag == expected
    assert (await driver.upload("x", b"changed")).etag != expected


@pytest.mark.asyncio
async def test_metadata_changes_do_not_change_content_etag():
    driver = MemoryDriver()
    first = await driver.upload("x", b"same", metadata={"kind": "old"})
    second = await driver.upload("x", b"same", metadata={"kind": "new"})
    assert first.etag == second.etag
    assert (await driver.info("x")).metadata == {"kind": "new"}
