"""SDK error classification must not treat arbitrary text as absence."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.storage.exceptions import StorageError, StorageFileNotFoundError


@pytest.mark.parametrize("operation", ["download", "delete", "info", "exists"])
@pytest.mark.parametrize("kind", ["not_found", "misleading", "server"])
async def test_gcs_uses_aiohttp_status(operation: str, kind: str) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    from quadkit.storage.backends.gcs import GCSDriver

    driver = GCSDriver.__new__(GCSDriver)
    driver.bucket = "bucket"
    driver._client = MagicMock()
    err = (
        aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.test"),
            (),
            status=404,
            message="missing",
        )
        if kind == "not_found"
        else aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.test"),
            (),
            status=503,
            message="404 Not Found",
        )
        if kind == "server"
        else RuntimeError("404 Not Found")
    )
    method = {
        "download": "download",
        "delete": "delete",
        "info": "download_metadata",
        "exists": "download_metadata",
    }[operation]
    setattr(driver._client, method, AsyncMock(side_effect=err))
    if kind == "not_found" and operation == "exists":
        assert await driver.exists("object") is False
    else:
        expected = StorageFileNotFoundError if kind == "not_found" else StorageError
        with pytest.raises(expected) as caught:
            await getattr(driver, operation)("object")
        if kind != "not_found":
            assert not isinstance(caught.value, StorageFileNotFoundError)


@pytest.mark.parametrize(
    ("code", "expected"),
    [("BlobNotFound", True), ("ContainerNotFound", False), (None, False)],
)
def test_azure_sdk_error_code(code: str | None, expected: bool) -> None:
    errors = pytest.importorskip("azure.core.exceptions")
    from quadkit.storage.backends._azure_helpers import is_blob_not_found

    exc = errors.ResourceNotFoundError("404 BlobNotFound")
    exc.error_code = code
    assert is_blob_not_found(exc) is expected
    assert not is_blob_not_found(RuntimeError("404 BlobNotFound"))
