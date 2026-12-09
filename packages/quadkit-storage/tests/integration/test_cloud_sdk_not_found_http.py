"""Exercise actual cloud SDK exception translation against a local HTTP double."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_real_sdks_translate_local_http_errors() -> None:
    aiohttp_web = pytest.importorskip("aiohttp.web")
    azure = pytest.importorskip("azure.storage.blob.aio")
    gcloud = pytest.importorskip("gcloud.aio.storage")
    from quadkit.storage.backends.azure import AzureDriver
    from quadkit.storage.backends.gcs import GCSDriver
    from quadkit.storage.exceptions import StorageError, StorageFileNotFoundError

    status = 404
    code = "BlobNotFound"

    async def respond(request):
        if request.path.startswith("/storage/"):
            return aiohttp_web.Response(status=status, text="404 Not Found")
        return aiohttp_web.Response(
            status=status,
            headers={"x-ms-error-code": code},
            text=f"<Error><Code>{code}</Code><Message>failure</Message></Error>",
            content_type="application/xml",
        )

    app = aiohttp_web.Application()
    app.router.add_route("*", "/{tail:.*}", respond)
    runner = aiohttp_web.AppRunner(app)
    await runner.setup()
    site = aiohttp_web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    azure_client = azure.ContainerClient(
        endpoint, "container", credential=None, retry_total=0
    )
    gcs_client = gcloud.Storage(api_root=endpoint, api_is_dev=True)
    az = AzureDriver.__new__(AzureDriver)
    az.account_name, az.container, az._container_client = (
        "local",
        "container",
        azure_client,
    )
    gs = GCSDriver.__new__(GCSDriver)
    gs.bucket, gs._client = "bucket", gcs_client
    try:
        with pytest.raises(StorageFileNotFoundError):
            await az.download("missing")
        with pytest.raises(StorageFileNotFoundError):
            await gs.download("missing")
        assert await gs.exists("missing") is False
        assert await az.exists("missing") is False
        code = "ContainerNotFound"
        with pytest.raises(StorageError) as caught:
            await az.download("missing")
        assert not isinstance(caught.value, StorageFileNotFoundError)
        # Azure SDK exists() consumes container-not-found before the driver sees it.
        assert await az.exists("missing") is False
        status, code = 403, "AuthorizationFailure"
        for driver in (az, gs):
            with pytest.raises(StorageError) as caught:
                await driver.download("missing")
            assert not isinstance(caught.value, StorageFileNotFoundError)
    finally:
        await azure_client.close()
        await gcs_client.close()
        await runner.cleanup()
