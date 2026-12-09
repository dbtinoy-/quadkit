"""Adversarial Host and HTTP compression negotiation boundaries."""

from __future__ import annotations

import gzip
from typing import Any

import pytest

from quadkit.web.middleware.compression import CompressionMiddleware
from quadkit.web.middleware.host import HostValidationMiddleware


async def _invoke(middleware: Any, scope: dict[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    await middleware(scope, receive, send)
    return messages


@pytest.mark.parametrize(
    "headers",
    [
        [(b"host", b"example.com"), (b"Host", b"evil.test")],
        [(b"host", b"[::1]evil")],
        [(b"host", b"[::1]:abc")],
        [(b"host", b"[::1]:65536")],
        [(b"host", b"[garbage]:80")],
        [(b"host", b"example.com:")],
        [(b"host", b"example.com:1:2")],
        [(b"host", b"example.com,evil.test")],
        [(b"host", b"example.com\x00")],
        [(b"host", b" example.com")],
        [(b"host", b"[::1%eth0]")],
    ],
)
@pytest.mark.parametrize("scope_type", ["http", "websocket"])
async def test_invalid_host_fails_closed(headers: Any, scope_type: str) -> None:
    called = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        called.append(True)

    messages = await _invoke(
        HostValidationMiddleware(app, ["example.com", "::1"]),
        {"type": scope_type, "headers": headers},
    )
    assert not called
    assert messages[0]["type"] == (
        "websocket.close" if scope_type == "websocket" else "http.response.start"
    )
    assert messages[0].get("code", messages[0].get("status")) == (
        1008 if scope_type == "websocket" else 400
    )


@pytest.mark.parametrize("host", [b"[::1]", b"[::1]:65535", b"EXAMPLE.COM:80"])
async def test_valid_hosts_on_websocket(host: bytes) -> None:
    called = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        called.append(True)

    await _invoke(
        HostValidationMiddleware(app, ["[::1]", "example.com"]),
        {"type": "websocket", "headers": [(b"host", host)]},
    )
    assert called


@pytest.mark.parametrize(
    "entry", ["foo:80", "a..com", "*.bad/name", "host_name", "[abc]", "-bad.test"]
)
def test_invalid_allowlist_fails_at_setup(entry: str) -> None:
    with pytest.raises(ValueError, match="invalid"):
        HostValidationMiddleware(None, [entry])


@pytest.mark.parametrize(
    ("encoding", "compressed"),
    [
        (b"gzip", True),
        (b"GZIP; q=0.5", True),
        (b"*;q=0.7", True),
        (b"gzip;q=0, *;q=1", False),
        (b"x-gzip", False),
        (b"gzip;q=0.000", False),
        (b"gzip;q=1.001", False),
        (b"gzip;q=nan", False),
        (b"gzip;foo=1", False),
        (b"gzip, gzip;q=0", False),
        (b"identity", False),
    ],
)
async def test_accept_encoding_and_cache_variation(
    encoding: bytes, compressed: bool
) -> None:
    payload = b"a" * 2000

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/plain"),
                    (b"Vary", b"Origin"),
                    (b"etag", b'"abc"'),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    messages = await _invoke(
        CompressionMiddleware(app),
        {"type": "http", "method": "GET", "headers": [(b"accept-encoding", encoding)]},
    )
    headers = [(k.lower(), v) for k, v in messages[0]["headers"]]
    assert (b"vary", b"Accept-Encoding") in headers
    assert (
        (b"content-encoding", b"gzip") in headers
        if compressed
        else not any(k == b"content-encoding" for k, _ in headers)
    )
    assert (
        gzip.decompress(messages[1]["body"]) if compressed else messages[1]["body"]
    ) == payload
    assert any(k == b"etag" for k, _ in headers) != compressed


@pytest.mark.parametrize(
    ("status", "extra"),
    [
        (200, [(b"Content-Encoding", b"br")]),
        (200, [(b"cache-control", b"no-transform")]),
        (206, [(b"content-range", b"bytes 0-1999/4000")]),
        (304, []),
        (200, [(b"content-digest", b"sha-256=:abc:")]),
        (200, [(b"trailer", b"content-digest")]),
    ],
)
async def test_existing_representation_is_not_transformed(
    status: int, extra: Any
) -> None:
    payload = b"a" * 2000

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"text/plain"), *extra],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    messages = await _invoke(
        CompressionMiddleware(app),
        {"type": "http", "method": "GET", "headers": [(b"accept-encoding", b"gzip")]},
    )
    assert messages[1]["body"] == payload
    assert (b"content-encoding", b"gzip") not in messages[0]["headers"]


async def test_arbitrary_streams_flush_first_chunk_without_buffering() -> None:
    seen: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"a" * 2000, "more_body": True}
        )
        assert len(seen) == 2
        await send({"type": "http.response.body", "body": b"end"})

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        seen.append(msg)

    await CompressionMiddleware(app)(
        {"type": "http", "method": "GET", "headers": [(b"accept-encoding", b"gzip")]},
        receive,
        send,
    )
    assert [m.get("body") for m in seen[1:]] == [b"a" * 2000, b"end"]


async def test_head_varies_without_compression_and_preserves_etag() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/plain"),
                    (b"vary", b"ORIGIN, Accept-Encoding"),
                    (b"etag", b'"x"'),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    messages = await _invoke(
        CompressionMiddleware(app),
        {"type": "http", "method": "HEAD", "headers": [(b"accept-encoding", b"gzip")]},
    )
    assert messages[0]["headers"].count((b"vary", b"ORIGIN, Accept-Encoding")) == 1
    assert len([k for k, v in messages[0]["headers"] if k.lower() == b"vary"]) == 1
    assert (b"etag", b'"x"') in messages[0]["headers"]


async def test_custom_compress_type_does_not_compress_multipart_stream() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"multipart/x-mixed-replace")],
            }
        )
        await send({"type": "http.response.body", "body": b"a" * 2000})

    messages = await _invoke(
        CompressionMiddleware(app, compress_types=("multipart/",)),
        {"type": "http", "method": "GET", "headers": [(b"accept-encoding", b"gzip")]},
    )
    assert messages[1]["body"] == b"a" * 2000
