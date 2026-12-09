"""Security regression tests for WebFetchConnector."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from quadkit.ai.mcp.connectors.web_fetch import WebFetchConnector


@pytest.mark.asyncio
async def test_web_fetch_rejects_non_http_scheme() -> None:
    connector = WebFetchConnector()

    result = await connector._web_fetch({"url": "file:///etc/passwd"})

    assert result.is_error
    assert (
        "http://" in result.content[0]["text"]
        or "https://" in result.content[0]["text"]
    )


@pytest.mark.asyncio
async def test_web_fetch_rejects_unsafe_initial_url() -> None:
    connector = WebFetchConnector()

    with patch(
        "quadkit.ai.mcp.connectors.web_fetch.is_safe_url_for_request",
        return_value=False,
    ):
        result = await connector._web_fetch({"url": "http://127.0.0.1/internal"})

    assert result.is_error
    assert "not publicly reachable" in result.content[0]["text"].lower()


@pytest.mark.asyncio
async def test_web_fetch_rejects_unsafe_redirect_target() -> None:
    connector = WebFetchConnector()

    class _FakeResponse:
        status = 302
        headers = {"Location": "http://169.254.169.254/latest/meta-data/"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, *args, **kwargs):
            return _FakeResponse()

    class _FakeAiohttp:
        class ClientTimeout:
            def __init__(self, total=None):
                self.total = total

        @staticmethod
        def ClientSession(*_args, **_kwargs):
            return _FakeSession()

    # First check (initial URL) passes, second (redirect target) fails.
    safety = [True, False]

    async def _to_thread(fn, *args, **kwargs):
        return safety.pop(0)

    with (
        patch(
            "quadkit.ai.mcp.connectors.web_fetch.is_safe_url_for_request",
            side_effect=lambda url: url.startswith("https://safe.example"),
        ),
        patch(
            "quadkit.ai.mcp.connectors.web_fetch.asyncio.to_thread",
            side_effect=_to_thread,
        ),
        patch.dict("sys.modules", {"aiohttp": _FakeAiohttp()}),
    ):
        result = await connector._web_fetch({"url": "https://safe.example/start"})

    assert result.is_error
    assert "redirect target" in result.content[0]["text"].lower()
