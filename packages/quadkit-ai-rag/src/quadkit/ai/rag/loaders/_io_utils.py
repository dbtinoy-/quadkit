"""Shared async file I/O helpers for document loaders."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from quadkit.ai.rag.exceptions import RAGError

#: Default cap for a single fetched web-response body (5 MiB). Guards the
#: URL-loading path against memory exhaustion from oversized responses.
DEFAULT_MAX_RESPONSE_BYTES = 5_000_000

#: Substrings marking a Content-Type as document-suitable. Checked only when
#: the server sends the header; responses without one are still accepted.
_TEXTUAL_CONTENT_MARKERS = ("text/", "html", "xml", "json", "javascript", "csv")


async def read_response_text_capped(resp: Any, limit: int, *, context: str) -> str:
    """Read an HTTP response body as text, enforcing type and size limits.

    Args:
        resp: Response object with ``headers`` and either a ``content``
            stream supporting ``iter_chunked`` (aiohttp) or a ``text()``
            coroutine (fallbacks and test doubles).
        limit: Maximum accepted body size in bytes.
        context: Loader name used in error messages.

    Raises:
        RAGError: If the Content-Type is binary, the declared
            Content-Length exceeds the limit, or the streamed body
            exceeds the limit.
    """
    headers = getattr(resp, "headers", None) or {}
    content_type = str(headers.get("Content-Type", "") or "")
    if content_type:
        lowered = content_type.lower()
        if not any(m in lowered for m in _TEXTUAL_CONTENT_MARKERS):
            raise RAGError(
                f"{context}: refusing non-text Content-Type {content_type!r}"
            )
    declared = headers.get("Content-Length", "")
    declared_n: int | None = None
    if declared != "":
        try:
            declared_n = int(str(declared))
        except (TypeError, ValueError):
            declared_n = None
    if declared_n is not None and declared_n > limit:
        raise RAGError(
            f"{context}: response declares {declared_n} bytes, over {limit} limit"
        )
    stream = getattr(getattr(resp, "content", None), "iter_chunked", None)
    if callable(stream):
        buf = bytearray()
        async for piece in stream(65536):
            raw = (
                piece
                if isinstance(piece, (bytes, bytearray))
                else str(piece).encode("utf-8", errors="replace")
            )
            buf += raw
            if len(buf) > limit:
                raise RAGError(f"{context}: response exceeded {limit} byte limit")
        return bytes(buf).decode("utf-8", errors="replace")
    text = await resp.text()
    if len(text.encode("utf-8", errors="replace")) > limit:
        raise RAGError(f"{context}: response exceeded {limit} byte limit")
    return str(text)


try:
    import aiofiles

    HAS_AIOFILES = True
except ImportError:
    HAS_AIOFILES = False


async def read_file_bytes(path: Path) -> bytes:
    """Read a file as bytes, using aiofiles when available."""
    if HAS_AIOFILES:
        async with aiofiles.open(path, "rb") as file_handle:
            return await file_handle.read()
    return await asyncio.to_thread(path.read_bytes)


async def read_file_text(path: Path, encoding: str = "utf-8") -> str:
    """Read a file as text, using aiofiles when available."""
    if HAS_AIOFILES:
        async with aiofiles.open(path, encoding=encoding) as file_handle:
            return await file_handle.read()
    return await asyncio.to_thread(path.read_text, encoding=encoding)
