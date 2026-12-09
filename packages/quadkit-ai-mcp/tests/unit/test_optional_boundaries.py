"""Optional-dependency boundaries: minimal install works, gaps name their extra.

Base is ``quadkit`` + ``quadkit-contracts`` (+ ``typing-extensions``) only.
``typer`` rides ``[cli]`` (never imported by the root/provider/module path),
``aiohttp`` + ``html2text`` ride ``[http]``, and ``google-auth`` rides
``[gdrive]``. Every missing-extra path must name its
``pip install quadkit-ai-mcp[<extra>]`` hint where the operator can see it.
"""

from __future__ import annotations

import builtins
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest


@contextmanager
def _blocked(*names: str) -> Iterator[None]:
    """Make *names* (and their submodules) unimportable in this process."""
    real_import = builtins.__import__

    def _guard(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.split(".")[0] in names:
            raise ImportError(f"blocked for boundary proof: {name}")
        return real_import(name, *args, **kwargs)

    removed = {m: sys.modules.pop(m) for m in list(sys.modules) if m.split(".")[0] in names}
    builtins.__import__ = _guard
    try:
        yield
    finally:
        builtins.__import__ = real_import
        sys.modules.update(removed)


def _error_text(result: Any) -> str:
    assert result.is_error
    return str(result.content[0]["text"])


class TestMissingHttpExtra:
    """Without ``aiohttp``, every HTTP connector names ``[http]``."""

    @pytest.mark.asyncio
    async def test_web_fetch_names_extra(self) -> None:
        """WebFetch surfaces the install hint, not a bare package name."""
        from quadkit.ai.mcp.connectors.web_fetch import WebFetchConnector

        with _blocked("aiohttp"):
            result = await WebFetchConnector().call_tool(
                "web_fetch", {"url": "https://example.com"}
            )
        assert "quadkit-ai-mcp[http]" in _error_text(result)

    @pytest.mark.asyncio
    async def test_web_search_names_extra(self) -> None:
        """WebSearch surfaces the install hint."""
        from quadkit.ai.mcp.connectors.web_search import WebSearchConnector

        with _blocked("aiohttp"):
            conn = WebSearchConnector(provider="brave", api_key="k")
            result = await conn.call_tool("web_search", {"query": "x"})
        assert "quadkit-ai-mcp[http]" in _error_text(result)

    @pytest.mark.asyncio
    async def test_github_names_extra(self) -> None:
        """GitHub fails at dispatch with the hint, not a sanitized API error."""
        from quadkit.ai.mcp.connectors.github import GitHubConnector

        with _blocked("aiohttp"):
            result = await GitHubConnector(token="t").call_tool(
                "github_list_repos", {"owner": "o"}
            )
        assert "quadkit-ai-mcp[http]" in _error_text(result)

    @pytest.mark.asyncio
    async def test_slack_names_extra(self) -> None:
        """Slack fails at dispatch with the hint, not a sanitized API error."""
        from quadkit.ai.mcp.connectors.slack import SlackConnector

        with _blocked("aiohttp"):
            result = await SlackConnector(bot_token="t").call_tool(
                "slack_list_channels", {}
            )
        assert "quadkit-ai-mcp[http]" in _error_text(result)

    @pytest.mark.asyncio
    async def test_drive_names_extra(self) -> None:
        """Drive fails at dispatch with the hint, not a sanitized API error."""
        from quadkit.ai.mcp.connectors.google_drive import GoogleDriveConnector

        with _blocked("aiohttp"):
            result = await GoogleDriveConnector(
                service_account_json="{}"
            ).call_tool("gdrive_list_files", {})
        assert "quadkit-ai-mcp[http]" in _error_text(result)

    @pytest.mark.asyncio
    async def test_drive_export_raises_instead_of_empty_string(self) -> None:
        """The export helper never reports missing-aiohttp as empty content."""
        from quadkit.ai.mcp.connectors.google_drive import GoogleDriveConnector

        conn = GoogleDriveConnector(service_account_json="{}")
        with _blocked("aiohttp"), pytest.raises(ImportError, match=r"quadkit-ai-mcp\[http\]"):
            await conn._drive_export("fid", "text/plain", "tok")


class TestMissingGdriveExtra:
    """Without ``google-auth``, Drive names ``[gdrive]``."""

    @pytest.mark.asyncio
    async def test_drive_names_gdrive_extra(self) -> None:
        """Credential setup failure points at the gdrive extra."""
        from quadkit.ai.mcp.connectors.google_drive import GoogleDriveConnector

        with _blocked("google"):
            result = await GoogleDriveConnector(
                service_account_json="{}"
            ).call_tool("gdrive_list_files", {})
        assert "quadkit-ai-mcp[gdrive]" in _error_text(result)


class TestMissingHtml2Text:
    """Without ``html2text``, HTML degrades with the ``[http]`` hint."""

    def test_html_fallback_names_extra(self) -> None:
        """The raw-HTML fallback tells the operator which extra converts."""
        from quadkit.ai.mcp.connectors.web_fetch import _decode_content

        with _blocked("html2text"):
            text = _decode_content(b"<p>hi</p>", "text/html")
        assert "quadkit-ai-mcp[http]" in text
        assert "<p>hi</p>" in text


class TestMinimalInstall:
    """The importable surface never requires an extra."""

    def test_core_imports_without_any_extra(self) -> None:
        """Root, module, provider, config and connectors import extra-free."""
        script = (
            "import sys;"
            "sys.modules.update({n: None for n in ["
            "'typer','jinja2','aiohttp','html2text','google.auth',"
            "'google.oauth2','google.auth.transport.requests']});"
            "import builtins;"
            "_r = builtins.__import__;"
            "builtins.__import__ = lambda n,*a,**k: (_ for _ in ()).throw("
            "ImportError(n)) if n.split('.')[0] in "
            "{'typer','jinja2','aiohttp','html2text','google'} "
            "else _r(n,*a,**k);"
            "import quadkit.ai.mcp;"
            "from quadkit.ai.mcp.module import MCPModule;"
            "from quadkit.ai.mcp.di.provider import MCPProvider;"
            "from quadkit.ai.mcp.config import MCPConfig;"
            "import quadkit.ai.mcp.connectors.web_fetch;"
            "import quadkit.ai.mcp.connectors.web_search;"
            "import quadkit.ai.mcp.connectors.github;"
            "import quadkit.ai.mcp.connectors.slack;"
            "import quadkit.ai.mcp.connectors.google_drive;"
            "import quadkit.ai.mcp.connectors.filesystem;"
            "import quadkit.ai.mcp.connectors.sql;"
            "print('minimal OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert "minimal OK" in proc.stdout
