"""Security regression tests for WebSearchConnector."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from quadkit.ai.mcp.connectors.web_search import WebSearchConnector


@pytest.mark.asyncio
async def test_web_search_requires_query() -> None:
    connector = WebSearchConnector(provider="brave", api_key="test-key")

    result = await connector._web_search({})

    assert result.is_error
    assert "query" in result.content[0]["text"].lower()


@pytest.mark.asyncio
async def test_web_search_requires_api_key() -> None:
    connector = WebSearchConnector(provider="brave", api_key="")

    result = await connector._web_search({"query": "quadkit"})

    assert result.is_error
    assert "api key" in result.content[0]["text"].lower()


@pytest.mark.asyncio
async def test_web_search_google_key_format_error_does_not_echo_key() -> None:
    secret = "TOPSECRET-without-colon"
    connector = WebSearchConnector(provider="google", api_key=secret)

    result = await connector._web_search({"query": "quadkit"})

    assert result.is_error
    text = result.content[0]["text"]
    assert "KEY:CX" in text
    assert secret not in text


def test_web_search_rejects_unsupported_provider() -> None:
    with pytest.raises(ValueError, match="Unsupported search provider"):
        WebSearchConnector(provider="evil", api_key="x")


@pytest.mark.asyncio
async def test_web_search_brave_uses_fixed_endpoint_and_does_not_echo_key() -> None:
    secret = "brave-secret-key"
    connector = WebSearchConnector(provider="brave", api_key=secret)
    calls: list[dict[str, object]] = []

    class _FakeResponse:
        async def json(self):
            return {
                "web": {
                    "results": [
                        {
                            "title": "Result",
                            "url": "https://example.com",
                            "description": "snippet",
                        }
                    ]
                }
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, *args, **kwargs):
            calls.append({"url": url, **kwargs})
            return _FakeResponse()

    class _FakeAiohttp:
        class ClientTimeout:
            def __init__(self, total=None):
                self.total = total

        @staticmethod
        def ClientSession(*_args, **_kwargs):
            return _FakeSession()

    with patch.dict("sys.modules", {"aiohttp": _FakeAiohttp()}):
        result = await connector._web_search({"query": "quadkit"})

    assert not result.is_error
    assert calls
    assert calls[0]["url"] == "https://api.search.brave.com/res/v1/web/search"
    rendered = str(result.content)
    assert secret not in rendered
