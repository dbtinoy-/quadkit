"""Document loaders for the Quadkit RAG pipeline."""

from __future__ import annotations

from quadkit.ai.rag.loaders.base import AbstractDocumentLoader
from quadkit.ai.rag.loaders.core import (
    CSVLoader,
    HTMLLoader,
    JSONLoader,
    MarkdownLoader,
    PDFLoader,
    TextLoader,
)
from quadkit.ai.rag.loaders.p1_loaders import (
    CodeLoader,
    DocxLoader,
    EmailLoader,
    ExcelLoader,
    SQLLoader,
    WebScraperLoader,
)
from quadkit.ai.rag.loaders.registry import (
    LoaderRegistry,
    SmartLoader,
    UnsupportedFormatError,
    build_default_registry,
)

__all__ = [
    "AbstractDocumentLoader",
    "CSVLoader",
    "CodeLoader",
    "DocxLoader",
    "EmailLoader",
    "ExcelLoader",
    "HTMLLoader",
    "JSONLoader",
    "LoaderRegistry",
    "MarkdownLoader",
    "PDFLoader",
    "SQLLoader",
    "SmartLoader",
    "TextLoader",
    "UnsupportedFormatError",
    "WebScraperLoader",
    "build_default_registry",
]
