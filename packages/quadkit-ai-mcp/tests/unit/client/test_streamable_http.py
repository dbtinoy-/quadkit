"""Unit tests for StreamableHttpClientTransport."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from quadkit.ai.mcp.client._transports import (
    StreamableHttpClientTransport,
)
from quadkit.ai.mcp.exceptions import MCPTransportError


# ---------------------------------------------------------------------------
# Fake aiohttp session + response
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        content_type: str = "application/json",
        json_body: Any = None,
        sse_frames: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.content_type = content_type
        self._json_body = json_body
        self._sse_frames = sse_frames or []
        self.headers = headers or {}
        self._posted: list[tuple[Any, dict[str, str] | None]] = []

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def json(self) -> Any:
        return self._json_body

    @property
    def content(self) -> "FakeStream":
        if self._sse_frames is not None:
            return FakeStream(self._sse_frames)
        return FakeStream([])

    def record_post(self, json: Any, headers: dict[str, str] | None) -> None:
        self._posted.append((json, headers))


class FakeStream:
    def __init__(self, frames: list[str]) -> None:
        self._frames = frames
        self._iter = None

    def __aiter__(self) -> "FakeStream":
        self._iter = iter(self._frames)
        return self

    async def __anext__(self) -> bytes:
        try:
            return next(self._iter).encode("utf-8")
        except StopIteration:
            raise StopAsyncIteration


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response
        self.closed = False
        self.headers_sent: dict[str, str] = {}
        self.posts: list[tuple[str, Any, dict[str, str] | None]] = []

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def post(self, url: str, *, json: Any, headers: dict[str, str] | None = None) -> FakeResponse:
        self.posts.append((url, json, headers))
        self._response.record_post(json, headers)
        return self._response

    async def close(self) -> None:
        self.closed = True


def _make_transport() -> StreamableHttpClientTransport:
    return StreamableHttpClientTransport(
        "http://localhost:9999/mcp",
        headers={"X-Custom": "yes"},
        request_timeout=5.0,
    )


def _patch_aiohttp(monkeypatch: pytest.MonkeyPatch, session: FakeSession) -> None:
    class FakeClientSession:
        def __init__(self, *, headers: dict[str, str], timeout: Any) -> None:
            self._session = session
            self.headers = headers
            self.timeout = timeout

        async def __aenter__(self) -> FakeSession:
            return self._session

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def close(self) -> None:
            await self._session.close()

        def post(self, *args: Any, **kwargs: Any) -> Any:
            return self._session.post(*args, **kwargs)

    import types

    fake_aiohttp = types.ModuleType("aiohttp")
    fake_aiohttp.ClientSession = FakeClientSession
    fake_aiohttp.ClientTimeout = lambda total: total
    import sys

    monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_receive_json(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = FakeResponse(
        status=200,
        content_type="application/json",
        json_body={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}},
    )
    session = FakeSession(resp)
    _patch_aiohttp(monkeypatch, session)

    t = _make_transport()
    await t.connect()
    await t.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    msg = await t.receive()
    assert msg["id"] == 1
    assert msg["result"] == {"tools": []}
    assert len(session.posts) == 1
    url, body, hdrs = session.posts[0]
    assert url == "http://localhost:9999/mcp"
    assert body["method"] == "tools/list"
    # No Mcp-Session-Id header before server sets one.
    assert hdrs is None or "Mcp-Session-Id" not in (hdrs or {})
    await t.disconnect()
    assert session.closed


@pytest.mark.asyncio
async def test_session_id_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = FakeResponse(
        status=200,
        content_type="application/json",
        json_body={"jsonrpc": "2.0", "id": 1, "result": {}},
        headers={"Mcp-Session-Id": "abc123"},
    )
    session = FakeSession(resp)
    _patch_aiohttp(monkeypatch, session)

    t = _make_transport()
    await t.connect()
    await t.send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    await t.receive()
    await t.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    await t.receive()
    # Second post should carry Mcp-Session-Id.
    _, _, hdrs2 = session.posts[1]
    assert hdrs2 is not None
    assert hdrs2.get("Mcp-Session-Id") == "abc123"
    await t.disconnect()


@pytest.mark.asyncio
async def test_sse_response_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    sse_payload = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","method":"notifications/message","params":{}}\n'
        "\n"
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
        "\n"
    )
    # Each async iteration over resp.content yields one line.
    lines = [ln + "\n" if not ln.endswith("\n") else ln
             for ln in sse_payload.split("\n")[:-1]]
    resp = FakeResponse(
        status=200,
        content_type="text/event-stream",
        sse_frames=lines,
    )
    session = FakeSession(resp)
    _patch_aiohttp(monkeypatch, session)

    t = _make_transport()
    await t.connect()
    await t.send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    msg = await t.receive()
    assert msg["id"] == 1
    assert msg["result"] == {"ok": True}
    await t.disconnect()


@pytest.mark.asyncio
async def test_http_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = FakeResponse(status=500, content_type="text/plain", json_body=None)
    session = FakeSession(resp)
    _patch_aiohttp(monkeypatch, session)

    t = _make_transport()
    await t.connect()
    await t.send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    with pytest.raises(MCPTransportError) as excinfo:
        await t.receive()
    assert "HTTP 500" in str(excinfo.value)
    await t.disconnect()


@pytest.mark.asyncio
async def test_receive_before_send_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession(FakeResponse(status=200, json_body={}))
    _patch_aiohttp(monkeypatch, session)

    t = _make_transport()
    await t.connect()
    with pytest.raises(MCPTransportError):
        await t.receive()
    await t.disconnect()


@pytest.mark.asyncio
async def test_sse_end_of_stream_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSE stream closes before any response frame arrives → transport error."""
    resp = FakeResponse(
        status=200,
        content_type="text/event-stream",
        sse_frames=[":comment\n", "\n"],
    )
    session = FakeSession(resp)
    _patch_aiohttp(monkeypatch, session)

    t = _make_transport()
    await t.connect()
    await t.send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    with pytest.raises(MCPTransportError) as excinfo:
        await t.receive()
    assert "closed SSE stream" in str(excinfo.value)
    await t.disconnect()



