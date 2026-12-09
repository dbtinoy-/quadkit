"""Web document loader for RAG."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
import urllib.parse

from quadkit.ai.rag.chunking.types import Chunk
from quadkit.ai.rag.loaders._io_utils import (
    DEFAULT_MAX_RESPONSE_BYTES,
    read_response_text_capped,
)
from quadkit.ai.rag.types import RAGError
from quadkit.contracts.security import is_safe_url_for_request
from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


class WebScraperLoader:
    """Scrape a web page and extract its text content.

    Uses ``ResilientHTTPClient`` (from ``quadkit-ai-llm``) for HTTP and
    BeautifulSoup for HTML parsing.

    Requires: beautifulsoup4
    Install: pip install 'quadkit-ai-rag[web]'
    """

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        follow_links: bool = False,
        max_links: int = 5,
        user_agent: str = "Quadkit-RAG/1.0",
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        """Initialize web scraper loader.

        Args:
            timeout: HTTP request timeout in seconds.
            follow_links: Whether to also scrape links found on the page.
            max_links: Maximum number of links to follow when
                ``follow_links=True``.
            user_agent: User-Agent header sent with requests.
            max_response_bytes: Maximum accepted response body size in
                bytes; larger responses raise ``RAGError``.
        """
        self.timeout = timeout
        self.follow_links = follow_links
        self.max_links = max_links
        self.user_agent = user_agent
        self.max_response_bytes = max_response_bytes

    async def load(self, source: str | Path) -> list[Chunk]:
        """Scrape a URL and return its text content as chunks.

        Args:
            source: URL to scrape (must start with ``http://`` or
                ``https://``).

        Returns:
            List of chunks (one per page when following links).

        Raises:
            ImportError: If beautifulsoup4 is not installed.
            RAGError: If the page cannot be fetched or parsed.
        """
        try:
            try:
                from bs4 import BeautifulSoup
            except ImportError as e:
                msg = "WebScraperLoader requires 'beautifulsoup4'. Install with: pip install 'quadkit-ai-rag[web]'"
                raise ImportError(msg) from e

            url = str(source)
            if not await asyncio.to_thread(is_safe_url_for_request, url):
                raise RAGError("Source URL is not publicly reachable")
            headers = {"User-Agent": self.user_agent}

            async def _fetch_and_parse(page_url: str) -> tuple[str, list[str]]:
                """Return (text_content, list_of_links)."""
                try:
                    import aiohttp
                except ImportError as _e:
                    msg = "WebScraperLoader requires 'aiohttp'. Install with: pip install 'quadkit-ai-rag[web]'"
                    raise ImportError(msg) from _e
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=self.timeout),
                ) as _session:
                    current_url = page_url
                    html: str | None = None
                    for _hop in range(6):
                        async with _session.get(
                            current_url, headers=headers, allow_redirects=False
                        ) as _resp:
                            if _resp.status in (301, 302, 303, 307, 308):
                                location = _resp.headers.get("Location", "")
                                if not location:
                                    raise RAGError(
                                        "Redirect response without Location header"
                                    )
                                current_url = urllib.parse.urljoin(
                                    current_url, location
                                )
                                if not await asyncio.to_thread(
                                    is_safe_url_for_request, current_url
                                ):
                                    raise RAGError(
                                        "Redirect target is not publicly reachable"
                                    )
                                continue
                            if _resp.status >= 400:
                                # An error page is not document content —
                                # surface the failure instead of loading it.
                                raise RAGError(f"Web fetch failed: HTTP {_resp.status}")
                            html = await read_response_text_capped(
                                _resp,
                                self.max_response_bytes,
                                context="WebScraperLoader",
                            )
                            break
                    if html is None:
                        raise RAGError("Too many redirects")

                def _parse() -> Any:
                    soup = BeautifulSoup(html, "html.parser")
                    for tag in soup(["script", "style", "nav", "footer"]):
                        tag.decompose()
                    text = soup.get_text(separator="\n", strip=True)
                    links: list[str] = []
                    if self.follow_links:
                        for a_tag in soup.find_all("a", href=True):
                            href = str(a_tag["href"])
                            if href.startswith("http"):
                                links.append(href)
                    return text, links[: self.max_links]

                return await asyncio.to_thread(_parse)

            chunks: list[Chunk] = []
            text, links = await _fetch_and_parse(url)
            chunks.append(
                Chunk(
                    text=text,
                    source=url,
                    chunk_index=0,
                    metadata={"source": url, "type": "web"},
                )
            )

            if self.follow_links:
                for link_idx, link_url in enumerate(links, start=1):
                    if not await asyncio.to_thread(is_safe_url_for_request, link_url):
                        logger.warning("link_blocked_unsafe_url")
                        continue
                    try:
                        link_text, _ = await _fetch_and_parse(link_url)
                        chunks.append(
                            Chunk(
                                text=link_text,
                                source=link_url,
                                chunk_index=link_idx,
                                metadata={
                                    "source": link_url,
                                    "type": "web",
                                    "parent": url,
                                },
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 — individual link failures are non-fatal
                        logger.warning(
                            "link_fetch_failed", error_type=type(exc).__name__
                        )

            return chunks

        except (ImportError, RAGError):
            raise
        except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
            raise RAGError(
                f"Failed to scrape web source ({type(exc).__name__})"
            ) from None


__all__ = ["WebScraperLoader"]
