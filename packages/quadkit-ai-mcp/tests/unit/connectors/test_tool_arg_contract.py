"""Tool-argument failure contract: malformed args are tool errors, not raises.

Handlers coerce untrusted ``arguments`` dicts. Before ``guard_tool_args``,
a non-string URL or a non-numeric limit escaped ``call_tool`` as a raw
``AttributeError``/``ValueError`` (an opaque protocol error at the MCP
boundary, a traceback to direct callers). Now every connector returns an
``MCPToolResult`` error naming only the failure class — never the value.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.ai.mcp.connectors.filesystem import FilesystemConnector
from quadkit.ai.mcp.connectors.github import GitHubConnector
from quadkit.ai.mcp.connectors.google_drive import GoogleDriveConnector
from quadkit.ai.mcp.connectors.slack import SlackConnector
from quadkit.ai.mcp.connectors.sql import SQLConnector
from quadkit.ai.mcp.connectors.web_fetch import WebFetchConnector
from quadkit.ai.mcp.connectors.web_search import WebSearchConnector
from quadkit.contracts.mcp.exceptions import MCPToolCallError


class _FakeDB:
    """Minimal stub satisfying the SQLConnector db protocol for arg tests."""

    def scoped_context(self) -> "_FakeDB":
        """Return self as the scoped context; no DB is ever touched."""
        return self

    async def __aenter__(self) -> "_FakeDB":
        """Enter the trivial scope."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Exit the trivial scope."""
        return None


def _text(result: Any) -> str:
    assert result.is_error
    return str(result.content[0]["text"])


@pytest.mark.asyncio
async def test_web_fetch_non_string_url_is_tool_error() -> None:
    """A dict URL is reported, not raised as AttributeError."""
    result = await WebFetchConnector().call_tool("web_fetch", {"url": {"u": 1}})
    assert "nonempty string" in _text(result)


@pytest.mark.asyncio
async def test_web_fetch_missing_url_is_tool_error() -> None:
    """A missing URL is reported with the same shape message."""
    result = await WebFetchConnector().call_tool("web_fetch", {})
    assert "nonempty string" in _text(result)


@pytest.mark.asyncio
async def test_web_fetch_non_numeric_timeout_is_tool_error() -> None:
    """A garbage timeout is converted, not raised as ValueError."""
    result = await WebFetchConnector().call_tool(
        "web_fetch", {"url": "https://example.com", "timeout": "abc"}
    )
    assert _text(result) == "Invalid tool arguments (ValueError)"


@pytest.mark.asyncio
# Note: timeout=0 is falsy, so `or 30` maps it to the default before the
# range check — falsy-means-unset is the pre-existing idiom here.
@pytest.mark.parametrize("timeout", [-5, 301, float("inf"), float("nan")])
async def test_web_fetch_timeout_range_is_enforced(timeout: float) -> None:
    """Timeouts outside (0, 300] are refused before any network use."""
    result = await WebFetchConnector().call_tool(
        "web_fetch", {"url": "https://example.com", "timeout": timeout}
    )
    assert "must be between 0 and 300" in _text(result)


@pytest.mark.asyncio
async def test_github_non_numeric_per_page_is_tool_error() -> None:
    """GitHub limits coerce through the shared contract."""
    result = await GitHubConnector(token="t").call_tool(
        "github_list_repos", {"owner": "o", "per_page": "many"}
    )
    assert _text(result) == "Invalid tool arguments (ValueError)"


@pytest.mark.asyncio
async def test_slack_non_numeric_limit_is_tool_error() -> None:
    """Slack limits coerce through the shared contract."""
    result = await SlackConnector(bot_token="t").call_tool(
        "slack_list_channels", {"limit": [1]}
    )
    assert _text(result) == "Invalid tool arguments (TypeError)"


@pytest.mark.asyncio
async def test_drive_non_numeric_limit_is_tool_error() -> None:
    """Drive limits coerce through the shared contract."""
    result = await GoogleDriveConnector(service_account_json="{}").call_tool(
        "gdrive_list_files", {"limit": "all"}
    )
    assert _text(result) == "Invalid tool arguments (ValueError)"


@pytest.mark.asyncio
async def test_sql_non_numeric_limit_is_tool_error() -> None:
    """SQL limits coerce through the shared contract."""
    conn = SQLConnector(db=_FakeDB(), allowed_tables=["orders"])
    result = await conn.call_tool(
        "sql_query", {"table": "orders", "limit": object()}
    )
    text = _text(result)
    assert text.startswith("Invalid tool arguments (")


@pytest.mark.asyncio
async def test_search_non_numeric_count_is_tool_error() -> None:
    """Search counts coerce through the shared contract."""
    conn = WebSearchConnector(provider="brave", api_key="k")
    result = await conn.call_tool("web_search", {"query": "x", "count": "several"})
    assert _text(result) == "Invalid tool arguments (ValueError)"


@pytest.mark.asyncio
async def test_filesystem_non_string_path_is_tool_error(
    tmp_path: Any,
) -> None:
    """Filesystem paths coerce through the shared contract."""
    conn = FilesystemConnector(root_dir=str(tmp_path))
    result = await conn.call_tool("read_file", {"path": {"p": 1}})
    assert _text(result).startswith("Invalid tool arguments (")


@pytest.mark.asyncio
async def test_unknown_tool_still_raises_typed() -> None:
    """The guard converts shape failures only; unknown tools still raise."""
    with pytest.raises(MCPToolCallError, match="Unknown web_fetch tool"):
        await WebFetchConnector().call_tool("nope", {})
