"""Missing-extra error quality: every optional import must name its extra.

Each test blocks the optional module via ``sys.modules[name] = None``
(which makes ``import name`` raise ``ImportError``) and asserts the
resulting error names the ``quadkit-ai-rag[<extra>]`` install target
instead of leaking a bare ``ModuleNotFoundError``.
"""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import patch

import pytest


def _blocked(*names: str) -> dict[str, Any]:
    return {name: None for name in names}


class TestMissingExtraHints:
    def test_flashrank_names_reranking_extra(self) -> None:
        from quadkit.ai.rag.reranking.strategies.flashrank import (
            FlashRankRerankerStrategy,
        )

        with (
            patch.dict(sys.modules, _blocked("flashrank")),
            pytest.raises(ImportError, match=r"quadkit-ai-rag\[reranking\]"),
        ):
            FlashRankRerankerStrategy()

    def test_llmlingua_names_compression_extra(self) -> None:
        from quadkit.ai.rag.context_compression.strategies.llmlingua2 import (
            LLMLingua2CompressorStrategy,
        )

        with (
            patch.dict(sys.modules, _blocked("llmlingua")),
            pytest.raises(ImportError, match=r"quadkit-ai-rag\[compression\]"),
        ):
            LLMLingua2CompressorStrategy()

    def test_token_chunker_names_token_extra(self) -> None:
        from quadkit.ai.rag.chunking.strategies.token import TokenChunker

        with (
            patch.dict(sys.modules, _blocked("tiktoken")),
            pytest.raises(ImportError, match=r"quadkit-ai-rag\[token\]"),
        ):
            TokenChunker()

    async def test_docx_loader_names_office_extra(self) -> None:
        from quadkit.ai.rag.loaders.office import DocxLoader

        with (
            patch.dict(sys.modules, _blocked("docx")),
            pytest.raises(ImportError, match=r"quadkit-ai-rag\[office\]"),
        ):
            await DocxLoader().load("dummy.docx")

    async def test_excel_loader_names_office_extra(self) -> None:
        from quadkit.ai.rag.loaders.office import ExcelLoader

        with (
            patch.dict(sys.modules, _blocked("openpyxl")),
            pytest.raises(ImportError, match=r"quadkit-ai-rag\[office\]"),
        ):
            await ExcelLoader().load("dummy.xlsx")

    async def test_web_scraper_names_web_extra(self) -> None:
        from quadkit.ai.rag.loaders.web import WebScraperLoader

        with (
            patch.dict(sys.modules, _blocked("bs4")),
            pytest.raises(ImportError, match=r"quadkit-ai-rag\[web\]"),
        ):
            await WebScraperLoader().load("https://example.com")
