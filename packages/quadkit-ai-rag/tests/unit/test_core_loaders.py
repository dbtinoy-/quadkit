"""Unit tests for the core document loaders (Text/PDF/Markdown/HTML).

Covers chunk shapes, markdown header splitting, sequential PDF chunk
indices, dependency-missing error propagation (ImportError stays
ImportError), and HTML fetch status handling.
"""

from __future__ import annotations

import re
import sys
from types import SimpleNamespace, TracebackType
from typing import Any, Self

import pytest

from quadkit.ai.rag.loaders.core import (
    HTMLLoader,
    MarkdownLoader,
    PDFLoader,
    TextLoader,
)
from quadkit.ai.rag.types import RAGError

# ---------------------------------------------------------------------------
# TextLoader
# ---------------------------------------------------------------------------


class TestTextLoader:
    @pytest.mark.asyncio
    async def test_load_text_file(self, tmp_path: Any) -> None:
        path = tmp_path / "doc.txt"
        path.write_text("hello world", encoding="utf-8")

        chunks = await TextLoader().load(path)

        assert len(chunks) == 1
        assert chunks[0].text == "hello world"
        assert chunks[0].source == str(path)
        assert chunks[0].chunk_index == 0
        assert chunks[0].metadata["type"] == "text"

    @pytest.mark.asyncio
    async def test_load_missing_file_raises_without_exposing_path(
        self, tmp_path: Any
    ) -> None:
        path = tmp_path / "private" / "nope.txt"
        with pytest.raises(RAGError, match="Failed to read text file") as exc_info:
            await TextLoader().load(path)
        assert str(path) not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_load_invalid_utf8_raises(self, tmp_path: Any) -> None:
        path = tmp_path / "binary.txt"
        path.write_bytes(b"\xff\xfe\x00\x01not-utf8")

        with pytest.raises(RAGError, match="Failed to read text file"):
            await TextLoader().load(path)


# ---------------------------------------------------------------------------
# PDFLoader
# ---------------------------------------------------------------------------


class _FakePdfPage:
    def __init__(self, text: str) -> None:
        self._text = text

    def extract_text(self) -> str:
        return self._text


def _fake_pypdf(pages: list[str], reader_error: Exception | None = None) -> Any:
    class _Reader:
        def __init__(self, stream: Any) -> None:  # noqa: ARG001
            if reader_error is not None:
                raise reader_error
            self.pages = [_FakePdfPage(t) for t in pages]

    return SimpleNamespace(PdfReader=_Reader)


class TestPDFLoader:
    @pytest.mark.asyncio
    async def test_missing_pypdf_raises_importerror(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "doc.pdf"
        path.write_bytes(b"%PDF-1.4 fake")
        monkeypatch.setitem(sys.modules, "pypdf", None)

        with pytest.raises(ImportError, match="pypdf"):
            await PDFLoader().load(path)

    @pytest.mark.asyncio
    async def test_missing_file_raises_filenotfound(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "pypdf", _fake_pypdf(["page"]))

        with pytest.raises(FileNotFoundError, match="PDF file not found"):
            await PDFLoader().load(tmp_path / "nope.pdf")

    @pytest.mark.asyncio
    async def test_one_chunk_per_nonempty_page_sequential_indices(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """chunk_index must stay sequential (Chunk contract) while the
        true page number lives in the metadata."""
        path = tmp_path / "doc.pdf"
        path.write_bytes(b"%PDF-1.4 fake")
        monkeypatch.setitem(
            sys.modules, "pypdf", _fake_pypdf(["Page one", "   ", "Page three"])
        )

        chunks = await PDFLoader().load(path)

        assert [c.text for c in chunks] == ["Page one", "Page three"]
        assert [c.chunk_index for c in chunks] == [0, 1]
        assert [c.metadata["page"] for c in chunks] == [1, 3]
        assert chunks[0].metadata["type"] == "pdf"
        assert chunks[0].source == str(path)

    @pytest.mark.asyncio
    async def test_parse_error_raises_ragerror(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4 fake")
        sentinel = "SENTINEL-sensitive-parser-error"
        monkeypatch.setitem(
            sys.modules,
            "pypdf",
            _fake_pypdf([], reader_error=ValueError(sentinel)),
        )

        with pytest.raises(RAGError, match="PDF parsing error") as exc_info:
            await PDFLoader().load(path)
        assert sentinel not in str(exc_info.value)


# ---------------------------------------------------------------------------
# MarkdownLoader
# ---------------------------------------------------------------------------


class TestMarkdownLoader:
    @pytest.mark.asyncio
    async def test_split_by_headers(self, tmp_path: Any) -> None:
        path = tmp_path / "doc.md"
        path.write_text("# Title\nintro\n## Sub\nsub text\n", encoding="utf-8")

        chunks = await MarkdownLoader().load(path)

        assert len(chunks) == 2
        assert chunks[0].text == "# Title\nintro"
        assert chunks[0].metadata["header"] == "Title"
        assert chunks[0].metadata["type"] == "markdown"
        assert chunks[0].chunk_index == 0
        assert chunks[1].text == "## Sub\nsub text\n"
        assert chunks[1].metadata["header"] == "Sub"
        assert chunks[1].chunk_index == 1

    @pytest.mark.asyncio
    async def test_text_before_first_header_gets_null_header(
        self, tmp_path: Any
    ) -> None:
        path = tmp_path / "doc.md"
        path.write_text("preamble line\n# Heading\nbody\n", encoding="utf-8")

        chunks = await MarkdownLoader().load(path)

        assert chunks[0].text == "preamble line"
        assert chunks[0].metadata["header"] is None
        assert chunks[1].metadata["header"] == "Heading"

    @pytest.mark.asyncio
    async def test_no_headers_single_chunk(self, tmp_path: Any) -> None:
        path = tmp_path / "doc.md"
        path.write_text("just text\nmore text\n", encoding="utf-8")

        chunks = await MarkdownLoader().load(path)

        assert len(chunks) == 1
        assert chunks[0].text == "just text\nmore text\n"
        assert chunks[0].metadata["header"] is None

    @pytest.mark.asyncio
    async def test_empty_file_no_chunks(self, tmp_path: Any) -> None:
        path = tmp_path / "doc.md"
        path.write_text("", encoding="utf-8")

        assert await MarkdownLoader().load(path) == []

    @pytest.mark.asyncio
    async def test_whitespace_only_preamble_skipped(self, tmp_path: Any) -> None:
        """A whitespace-only section before the first header must not
        produce a zero-content chunk."""
        path = tmp_path / "doc.md"
        path.write_text("  \n# H\nbody\n", encoding="utf-8")

        chunks = await MarkdownLoader().load(path)

        assert len(chunks) == 1
        assert chunks[0].text == "# H\nbody\n"
        assert chunks[0].metadata["header"] == "H"

    @pytest.mark.asyncio
    async def test_missing_file_raises(self, tmp_path: Any) -> None:
        with pytest.raises(RAGError, match="Failed to read Markdown"):
            await MarkdownLoader().load(tmp_path / "nope.md")


# ---------------------------------------------------------------------------
# HTMLLoader
# ---------------------------------------------------------------------------


class _FakeSoup:
    """BeautifulSoup stand-in: strips script/style, removes tags."""

    def __init__(self, html: str, parser: str) -> None:  # noqa: ARG002
        self._html = html

    def __call__(self, tags: list[str]) -> list[Any]:  # noqa: ARG002
        return []

    def get_text(self, separator: str = "\n", strip: bool = True) -> str:
        text = re.sub(r"<script[\s\S]*?</script>", separator, self._html)
        text = re.sub(r"<style[\s\S]*?</style>", separator, text)
        text = re.sub(r"<[^>]+>", separator, text)
        if strip:
            lines = [line.strip() for line in text.split(separator)]
            return separator.join(line for line in lines if line)
        return text


class _FakeAiohttpResponse:
    def __init__(
        self, status: int, body: str, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self._body = body
        self.headers: dict[str, str] = dict(headers or {})

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False


class _FakeAiohttpClientSession:
    _response: _FakeAiohttpResponse  # set by _fake_aiohttp before each use

    def __init__(self, timeout: Any = None) -> None:  # noqa: ARG002
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False

    def get(self, url: str, **kwargs: Any) -> _FakeAiohttpResponse:  # noqa: ARG002
        return type(self)._response


def _fake_aiohttp(
    status: int, body: str, headers: dict[str, str] | None = None
) -> Any:
    _FakeAiohttpClientSession._response = _FakeAiohttpResponse(
        status, body, headers
    )
    return SimpleNamespace(
        ClientSession=_FakeAiohttpClientSession,
        ClientTimeout=lambda total: total,
    )


class TestHTMLLoader:
    @pytest.mark.asyncio
    async def test_load_html_file_strips_scripts(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "page.html"
        path.write_text(
            "<html><body><script>evil()</script>"
            "<style>p{}</style><h1>Title</h1><p>Body</p></body></html>",
            encoding="utf-8",
        )
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )

        chunks = await HTMLLoader().load(path)

        assert len(chunks) == 1
        assert chunks[0].text == "Title\nBody"
        assert chunks[0].source == str(path)
        assert chunks[0].metadata["type"] == "html"

    @pytest.mark.asyncio
    async def test_missing_bs4_raises_importerror(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing dependency must stay an ImportError (install hint),
        not get wrapped into a RAGError."""
        path = tmp_path / "page.html"
        path.write_text("<p>x</p>", encoding="utf-8")
        monkeypatch.setitem(sys.modules, "bs4", None)

        with pytest.raises(ImportError, match="beautifulsoup4"):
            await HTMLLoader().load(path)

    @pytest.mark.asyncio
    async def test_url_error_status_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An HTTP error page is not document content — it must fail,
        not be loaded as the document."""
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )
        monkeypatch.setitem(sys.modules, "aiohttp", _fake_aiohttp(404, "Not Found"))
        monkeypatch.setattr(
            "quadkit.contracts.security.is_safe_url_for_request", lambda _url: True
        )

        with pytest.raises(RAGError, match="HTTP 404"):
            await HTMLLoader().load("https://example.com/missing")

    @pytest.mark.asyncio
    async def test_url_success_loads_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )
        monkeypatch.setitem(
            sys.modules, "aiohttp", _fake_aiohttp(200, "<h1>Remote</h1><p>OK</p>")
        )
        monkeypatch.setattr(
            "quadkit.contracts.security.is_safe_url_for_request", lambda _url: True
        )

        chunks = await HTMLLoader().load("https://example.com/page")

        assert chunks[0].text == "Remote\nOK"
        assert chunks[0].source == "https://example.com/page"

    @pytest.mark.asyncio
    async def test_url_oversized_body_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )
        monkeypatch.setitem(
            sys.modules, "aiohttp", _fake_aiohttp(200, "<p>" + ("x" * 500) + "</p>")
        )
        monkeypatch.setattr(
            "quadkit.contracts.security.is_safe_url_for_request", lambda _url: True
        )

        with pytest.raises(RAGError, match="exceeded 50 byte limit"):
            await HTMLLoader(max_response_bytes=50).load("https://example.com/big")

    @pytest.mark.asyncio
    async def test_url_binary_content_type_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )
        monkeypatch.setitem(
            sys.modules,
            "aiohttp",
            _fake_aiohttp(200, "binary", {"Content-Type": "application/pdf"}),
        )
        monkeypatch.setattr(
            "quadkit.contracts.security.is_safe_url_for_request", lambda _url: True
        )

        with pytest.raises(RAGError, match="non-text Content-Type"):
            await HTMLLoader().load("https://example.com/doc.pdf")

    @pytest.mark.asyncio
    async def test_missing_file_raises(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )
        with pytest.raises(RAGError, match="Failed to load HTML"):
            await HTMLLoader().load(tmp_path / "nope.html")

    @pytest.mark.asyncio
    async def test_url_initial_unsafe_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )
        monkeypatch.setitem(sys.modules, "aiohttp", _fake_aiohttp(200, "<p>nope</p>"))
        monkeypatch.setattr(
            "quadkit.contracts.security.is_safe_url_for_request", lambda _url: False
        )

        with pytest.raises(RAGError, match="not publicly reachable"):
            await HTMLLoader().load("http://127.0.0.1/internal")

    @pytest.mark.asyncio
    async def test_url_redirect_to_unsafe_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            sys.modules, "bs4", SimpleNamespace(BeautifulSoup=_FakeSoup)
        )

        class _RedirectResponse(_FakeAiohttpResponse):
            def __init__(self) -> None:
                super().__init__(302, "")
                self.headers = {"Location": "http://169.254.169.254/meta"}

        class _Session(_FakeAiohttpClientSession):
            def get(self, url: str, **kwargs: Any) -> _FakeAiohttpResponse:  # noqa: ARG002
                return _RedirectResponse()

        fake_aiohttp = SimpleNamespace(
            ClientSession=_Session,
            ClientTimeout=lambda total: total,
        )
        monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

        def _safe(url: str) -> bool:
            return "169.254.169.254" not in url

        monkeypatch.setattr("quadkit.contracts.security.is_safe_url_for_request", _safe)

        with pytest.raises(RAGError, match="not publicly reachable"):
            await HTMLLoader().load("https://example.com/start")
