"""Multipart shape, cleanup and stream positioning with an S3 protocol double."""

import asyncio
import io

import pytest

from quadkit.storage.backends._s3_upload_mixin import _S3UploadMixin
from quadkit.storage.backends.s3 import S3Driver
from quadkit.storage.exceptions import StorageError


class Client:
    def __init__(self):
        self.parts = []
        self.events = []
        self.object = None
        self.started = asyncio.Event()
        self.block = False

    async def create_multipart_upload(self, **kwargs):
        self.events.append("create")
        return {"UploadId": "id"}

    async def upload_part(self, **kwargs):
        self.started.set()
        if self.block:
            await asyncio.Event().wait()
        self.parts.append(kwargs["Body"])
        return {"ETag": '"etag"'}

    async def complete_multipart_upload(self, **kwargs):
        self.events.append("complete")
        assert self.parts
        assert all(len(p) >= 5 * 1024**2 for p in self.parts[:-1])
        self.object = b"".join(self.parts)
        return {"ETag": '"done"'}

    async def abort_multipart_upload(self, **kwargs):
        self.events.append("abort")

    async def put_object(self, **kwargs):
        self.events.append("put")
        self.object = kwargs["Body"]
        return {"ETag": '"empty"'}


class Host(_S3UploadMixin):
    bucket = "bucket"
    multipart_threshold = 5 * 1024**2
    multipart_chunk_size = 5 * 1024**2

    def __init__(self, client):
        self.client = client

    async def _get_client(self):
        return self.client

    def _build_sse_params(self):
        return {}


@pytest.mark.asyncio
async def test_variable_stream_chunks_are_repacked_and_snapshotted():
    client = Client()
    host = Host(client)
    size = host.multipart_chunk_size

    async def chunks():
        buffer = bytearray(b"a" * (size // 2))
        yield buffer
        buffer[:] = b"b" * len(buffer)
        yield memoryview(buffer)
        buffer[:] = b"c" * len(buffer)
        yield b"d" * (size + 3)

    info = await host._upload_large_file("key", chunks())
    assert client.events == ["create", "complete"]
    assert client.parts == [
        b"a" * (size // 2) + b"b" * (size // 2),
        b"d" * size,
        b"ddd",
    ]
    assert info.size == 2 * size + 3
    assert client.object == b"".join(client.parts)


@pytest.mark.asyncio
async def test_short_reads_are_coalesced_and_empty_stream_uses_put():
    client = Client()
    host = Host(client)
    host.multipart_chunk_size = 4

    # A service double with a small part limit lets us exercise short reads.
    async def complete(**kwargs):
        client.events.append("complete")
        client.object = b"".join(client.parts)
        return {"ETag": "done"}

    client.complete_multipart_upload = complete

    class ShortReader:
        def __init__(self):
            self.file = io.BytesIO(b"abcdefghi")

        def read(self, size):
            return self.file.read(min(size, 2))

    info = await host._upload_large_file("key", ShortReader())
    assert client.parts == [b"abcd", b"efgh", b"i"]
    assert info.size == 9
    empty_client = Client()

    async def empty():
        yield b""

    info = await Host(empty_client)._upload_large_file("key", empty())
    assert info.size == 0
    assert empty_client.events == ["create", "abort", "put"]
    assert empty_client.object == b""


@pytest.mark.asyncio
async def test_cancel_and_bad_chunks_abort_without_completing():
    client = Client()
    client.block = True
    host = Host(client)
    host.multipart_chunk_size = 4
    task = asyncio.create_task(host._upload_large_file("key", b"abcdefgh"))
    await client.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.events == ["create", "abort"]

    client = Client()

    async def bad():
        yield object()

    with pytest.raises(StorageError, match="outcome may be unknown"):
        await Host(client)._upload_large_file("key", bad())
    assert client.events == ["create", "abort"]


@pytest.mark.asyncio
async def test_seekable_size_is_remaining_bytes_and_position_is_preserved():
    driver = object.__new__(S3Driver)
    driver.multipart_threshold = 5
    source = io.BytesIO(b"0123456789")
    source.seek(8)
    assert await driver._get_file_size(source) == 2
    assert source.tell() == 8


@pytest.mark.parametrize(
    ("threshold", "chunk"),
    [
        (0, 5 * 1024**2),
        (True, 5 * 1024**2),
        (1, 0),
        (1, 5 * 1024**2 - 1),
        (1, 5 * 1024**3 + 1),
    ],
)
def test_s3_rejects_invalid_multipart_settings(threshold, chunk):
    pytest.importorskip("aiobotocore")
    with pytest.raises(ValueError, match="multipart_"):
        S3Driver(
            bucket="test", multipart_threshold=threshold, multipart_chunk_size=chunk
        )


@pytest.mark.asyncio
async def test_part_limit_aborts_and_does_not_complete():
    client = Client()
    host = Host(client)
    host.multipart_chunk_size = 1
    with pytest.raises(StorageError, match="outcome may be unknown") as error:
        await host._upload_large_file("key", b"x" * 10_001)
    assert isinstance(error.value.__cause__, ValueError)
    assert len(client.parts) == 10_000
    assert client.events == ["create", "abort"]


@pytest.mark.asyncio
async def test_lost_completion_reply_may_follow_a_committed_object():
    client = Client()
    host = Host(client)
    host.multipart_chunk_size = 4

    async def committed_but_lost(**kwargs):
        client.object = b"".join(client.parts)
        client.events.append("complete")
        raise ConnectionError("private backend details")

    client.complete_multipart_upload = committed_but_lost
    with pytest.raises(StorageError, match="outcome may be unknown") as error:
        await host._upload_large_file("key", b"abcd")
    assert "private backend details" not in str(error.value)
    assert isinstance(error.value.__cause__, ConnectionError)
    assert client.object == b"abcd"
    assert client.events == ["create", "complete", "abort"]


@pytest.mark.asyncio
async def test_part_size_is_fixed_for_the_duration_of_an_upload():
    client = Client()
    host = Host(client)
    host.multipart_chunk_size = 4

    async def complete(**kwargs):
        client.events.append("complete")
        return {"ETag": "done"}

    client.complete_multipart_upload = complete

    async def chunks():
        yield b"ab"
        host.multipart_chunk_size = 1
        yield b"cdef"

    await host._upload_large_file("key", chunks())
    assert client.parts == [b"abcd", b"ef"]


@pytest.mark.asyncio
async def test_real_sdk_http_round_trip_against_local_s3_double():
    """Exercise aiobotocore serialization and checksums, not a real S3 service."""
    pytest.importorskip("aiobotocore")
    import base64
    import hashlib

    from aiohttp import web

    received = []
    events = []

    async def handler(request):
        if request.method == "POST" and "uploads" in request.query:
            events.append("create")
            return web.Response(
                text="<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>",
                content_type="application/xml",
            )
        if request.method == "PUT" and "partNumber" in request.query:
            body = await request.read()
            checksum = base64.b64encode(hashlib.sha256(body).digest()).decode()
            assert request.headers["x-amz-checksum-sha256"] == checksum
            received.append(body)
            return web.Response(headers={"ETag": '"part"'})
        if request.method == "POST" and "uploadId" in request.query:
            events.append("complete")
            body = await request.read()
            assert b"ChecksumSHA256" in body
            return web.Response(
                text="<CompleteMultipartUploadResult><ETag>done</ETag></CompleteMultipartUploadResult>",
                content_type="application/xml",
            )
        if request.method == "DELETE" and "uploadId" in request.query:
            events.append("abort")
            return web.Response(status=204)
        raise AssertionError(f"Unexpected {request.method} {request.rel_url}")

    app = web.Application(client_max_size=6 * 1024**2)
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    driver = S3Driver(
        bucket="bucket",
        endpoint_url=f"http://127.0.0.1:{port}",
        region="us-east-1",
        access_key="test",
        secret_key="test",
    )
    size = 5 * 1024**2

    async def chunks():
        yield b"a" * (size // 2)
        yield b"b" * (size // 2 + 4)

    try:
        info = await driver.upload("path", chunks())
        assert info.size == size + 4
        assert received == [b"a" * (size // 2) + b"b" * (size // 2), b"bbbb"]
        assert events == ["create", "complete"]
    finally:
        if driver._client_ctx is not None:
            await driver._client_ctx.__aexit__(None, None, None)
        await runner.cleanup()
