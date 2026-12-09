"""Document loaders for RAG.

Load documents from various sources (PDF, HTML, Markdown, JSON, CSV, etc.).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from quadkit.ai.rag.chunking.types import Chunk
from quadkit.ai.rag.loaders._io_utils import (
    DEFAULT_MAX_RESPONSE_BYTES,
    read_response_text_capped,
)
from quadkit.ai.rag.loaders.base import AbstractDocumentLoader as AbstractDocumentLoader
from quadkit.ai.rag.loaders.structured import CSVLoader as CSVLoader
from quadkit.ai.rag.loaders.structured import JSONLoader as JSONLoader
from quadkit.ai.rag.types import RAGError

try:
    import aiofiles

    HAS_AIOFILES = True
except ImportError:
    HAS_AIOFILES = False


class TextLoader(AbstractDocumentLoader):
    """Load plain text files.

    Example:
        >>> loader = TextLoader()
        >>> chunks = await loader.load("document.txt")
    """

    async def load(self, source: str | Path) -> list[Chunk]:
        """Load text file.

        Args:
            source: Path to text file

        Returns:
            Single chunk with file content

        Raises:
            RAGError: If file cannot be read
        """
        try:
            path = Path(source)

            # Read file asynchronously
            if HAS_AIOFILES:
                async with aiofiles.open(path, encoding="utf-8") as f:
                    content = await f.read()
            else:
                content = await asyncio.to_thread(path.read_text, encoding="utf-8")

            return [
                Chunk(
                    text=content,
                    source=str(path),
                    chunk_index=0,
                    metadata={
                        "source": str(path),
                        "type": "text",
                    },
                ),
            ]

        except (OSError, UnicodeDecodeError) as exc:
            raise RAGError(f"Failed to read text file ({type(exc).__name__})") from None
        except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
            raise RAGError(
                f"Unexpected error loading text file ({type(exc).__name__})"
            ) from None


class PDFLoader(AbstractDocumentLoader):
    """Load PDF documents.

    Requires: pypdf
    """

    async def load(self, source: str | Path) -> list[Chunk]:
        """Load PDF file.

        Args:
            source: Path to PDF file

        Returns:
            List of chunks (one per non-empty page; ``chunk_index`` is
            sequential, the true page number is kept in the metadata)

        Raises:
            RAGError: If PDF cannot be read
        """
        try:
            try:
                import pypdf  # optional dependency
            except ImportError as e:
                msg = (
                    "PDF loading requires the 'pypdf' package. "
                    "Install with: pip install 'quadkit-ai-rag[pdf]'"
                )
                raise ImportError(msg) from e

            path = Path(source)
            exists = await asyncio.to_thread(path.exists)
            if not exists:
                raise FileNotFoundError("PDF file not found")

            # Load PDF asynchronously
            def _load_pdf() -> Any:
                chunks: list[Chunk] = []
                try:
                    with open(path, "rb") as f:
                        reader = pypdf.PdfReader(f)
                        for page_num, page in enumerate(reader.pages):
                            text = page.extract_text()
                            if text.strip():
                                chunks.append(
                                    Chunk(
                                        text=text,
                                        source=str(path),
                                        chunk_index=len(chunks),
                                        metadata={
                                            "source": str(path),
                                            "page": page_num + 1,
                                            "type": "pdf",
                                        },
                                    ),
                                )
                except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
                    raise RAGError(
                        f"PDF parsing error ({type(exc).__name__})"
                    ) from None
                return chunks

            return await asyncio.to_thread(_load_pdf)

        except (FileNotFoundError, ImportError, RAGError):
            raise
        except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
            raise RAGError(f"Failed to load PDF ({type(exc).__name__})") from None


class MarkdownLoader(AbstractDocumentLoader):
    """Load Markdown documents.

    Preserves structure while extracting text.
    """

    async def load(self, source: str | Path) -> list[Chunk]:
        """Load Markdown file.

        Args:
            source: Path to Markdown file

        Returns:
            Chunks split by headers

        Raises:
            RAGError: If file cannot be read
        """
        try:
            path = Path(source)

            # Read file asynchronously
            if HAS_AIOFILES:
                async with aiofiles.open(path, encoding="utf-8") as f:
                    content = await f.read()
            else:
                content = await asyncio.to_thread(path.read_text, encoding="utf-8")

            # Split by headers (simple approach)
            chunks: list[Chunk] = []
            current_chunk: list[str] = []
            current_header = None

            for line in content.split("\n"):
                if line.startswith("#"):
                    # Save previous chunk (skip whitespace-only sections)
                    if current_chunk and "\n".join(current_chunk).strip():
                        chunks.append(
                            Chunk(
                                text="\n".join(current_chunk),
                                source=str(path),
                                chunk_index=len(chunks),
                                metadata={
                                    "source": str(path),
                                    "header": current_header,
                                    "type": "markdown",
                                },
                            ),
                        )
                    # Start new chunk
                    current_header = line.strip("# ")
                    current_chunk = [line]
                else:
                    current_chunk.append(line)

            # Save last chunk (skip whitespace-only sections)
            if current_chunk and "\n".join(current_chunk).strip():
                chunks.append(
                    Chunk(
                        text="\n".join(current_chunk),
                        source=str(path),
                        chunk_index=len(chunks),
                        metadata={
                            "source": str(path),
                            "header": current_header,
                            "type": "markdown",
                        },
                    ),
                )
        except (OSError, UnicodeDecodeError) as exc:
            raise RAGError(f"Failed to read Markdown ({type(exc).__name__})") from None
        except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
            raise RAGError(
                f"Unexpected error loading Markdown ({type(exc).__name__})"
            ) from None
        else:
            return chunks


class HTMLLoader(AbstractDocumentLoader):
    """Load HTML documents.

    Requires: beautifulsoup4
    """

    def __init__(self, *, max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES) -> None:
        """Initialize the HTML loader.

        Args:
            max_response_bytes: Maximum accepted URL-response body size in
                bytes; larger responses raise ``RAGError``.
        """
        self.max_response_bytes = max_response_bytes

    async def load(self, source: str | Path) -> list[Chunk]:
        """Load HTML file or URL.

        Args:
            source: Path or URL to HTML

        Returns:
            Single chunk with extracted text

        Raises:
            RAGError: If HTML cannot be parsed
        """
        try:
            try:
                from bs4 import BeautifulSoup
            except ImportError as e:
                msg = (
                    "HTML loading requires 'beautifulsoup4' package. "
                    "Install with: pip install 'quadkit-ai-rag[web]'"
                )
                raise ImportError(msg) from e
            # Handle URL vs file path
            if str(source).startswith(("http://", "https://")):
                # Load from URL
                try:
                    import aiohttp
                except ImportError as _e:
                    msg = (
                        "HTML loading from URLs requires 'aiohttp' package. "
                        "Install with: pip install 'quadkit-ai-rag[web]'"
                    )
                    raise ImportError(msg) from _e
                import urllib.parse

                from quadkit.contracts.security import is_safe_url_for_request

                url = str(source)
                if not await asyncio.to_thread(is_safe_url_for_request, url):
                    raise RAGError("Source URL is not publicly reachable")

                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=30.0),
                ) as _session:
                    current_url = url
                    html = None
                    for _hop in range(6):
                        async with _session.get(
                            current_url, allow_redirects=False
                        ) as _resp:
                            if _resp.status in (301, 302, 303, 307, 308):
                                location = _resp.headers.get("Location", "")
                                if not location:
                                    raise RAGError(
                                        "HTML redirect response missing Location header"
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
                                raise RAGError(
                                    f"HTML fetch failed: HTTP {_resp.status}"
                                )
                            html = await read_response_text_capped(
                                _resp,
                                self.max_response_bytes,
                                context="HTMLLoader",
                            )
                            break
                    if html is None:
                        raise RAGError("HTML fetch failed: too many redirects")
            else:
                # Load from file
                path = Path(source)
                if HAS_AIOFILES:
                    async with aiofiles.open(path, encoding="utf-8") as f:
                        html = await f.read()
                else:
                    html = await asyncio.to_thread(path.read_text, encoding="utf-8")

            # Parse HTML
            def _parse_html() -> Any:
                soup = BeautifulSoup(html, "html.parser")
                # Remove script and style elements
                for script in soup(["script", "style"]):
                    script.decompose()
                return soup.get_text(separator="\n", strip=True)

            text = await asyncio.to_thread(_parse_html)

            return [
                Chunk(
                    text=text,
                    source=str(source),
                    chunk_index=0,
                    metadata={
                        "source": str(source),
                        "type": "html",
                    },
                ),
            ]

        except (ImportError, RAGError):
            raise
        except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
            raise RAGError(f"Failed to load HTML ({type(exc).__name__})") from None
