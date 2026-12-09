"""
Document preprocessing modules.

This package provides modular document preprocessing capabilities
including OCR, table extraction, and metadata enrichment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from quadkit.ai.rag.exceptions import PreprocessingError
from quadkit.ai.rag.preprocessing.base import AbstractPreprocessor
from quadkit.ai.rag.preprocessing.document import PreprocessedDocument
from quadkit.ai.rag.preprocessing.enricher import MetadataEnricher
from quadkit.ai.rag.preprocessing.ocr import OCRPreprocessor
from quadkit.ai.rag.preprocessing.pipeline import (
    PreprocessingPipeline,
    preprocess_document,
)
from quadkit.ai.rag.preprocessing.tables import TableExtractor
from quadkit.ai.rag.preprocessing.types import (
    DocumentMetadata,
    DocumentType,
    ExtractedImage,
    ExtractedTable,
    TableFormat,
)

__all__ = [
    "AbstractPreprocessor",
    "DocumentMetadata",
    "DocumentType",
    "ExtractedImage",
    "ExtractedTable",
    "MetadataEnricher",
    "OCRPreprocessor",
    "PreprocessedDocument",
    "PreprocessingError",
    "PreprocessingPipeline",
    "TableExtractor",
    "TableFormat",
    "preprocess_document",
]
