"""
Simplified preprocessing pipeline after modular refactoring.

Keeps only the essential pipeline functionality.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from quadkit.ai.rag.preprocessing.base import AbstractPreprocessor
from quadkit.ai.rag.preprocessing.document import PreprocessedDocument
from quadkit.ai.rag.preprocessing.enricher import MetadataEnricher
from quadkit.ai.rag.preprocessing.ocr import OCRPreprocessor
from quadkit.ai.rag.preprocessing.tables import TableExtractor
from quadkit.ai.rag.preprocessing.types import DocumentType


class PreprocessingPipeline:
    """Simplified document preprocessing pipeline.

    Provides a clean interface for document preprocessing
    with support for OCR, table extraction, and metadata enrichment.
    """

    def __init__(self, preprocessors: list[AbstractPreprocessor] | None = None):
        """Initialize preprocessing pipeline.

        Args:
            preprocessors: List of preprocessors to run in sequence.
        """
        self.preprocessors = preprocessors or []

    def add_preprocessor(self, preprocessor: AbstractPreprocessor) -> None:
        """Add a preprocessor to the pipeline.

        Args:
            preprocessor: Preprocessor to add.
        """
        self.preprocessors.append(preprocessor)

    async def preprocess(
        self,
        content: str,
        doc_type: DocumentType = DocumentType.UNKNOWN,
        **kwargs: Any,
    ) -> PreprocessedDocument:
        """Process document through pipeline.

        Args:
            content: Document content to process.
            doc_type: Type of document. When not UNKNOWN, it is applied to
                the result metadata (user-provided knowledge wins over the
                preprocessors' detection).
            **kwargs: Additional processing parameters.

        Returns:
            Preprocessed document with extracted information and a
            populated ``processing_time``.
        """
        start = time.monotonic()
        current_content = content
        current_metadata = None
        images = []
        tables = []

        # Run each preprocessor in sequence
        for preprocessor in self.preprocessors:
            result = await preprocessor.preprocess(current_content, **kwargs)
            current_content = result.content
            if current_metadata is None:
                current_metadata = result.metadata
            elif result.metadata is not None:
                # Merge metadata (guard: a preprocessor may return None)
                if hasattr(current_metadata, "merge"):
                    current_metadata.merge(result.metadata)

            if hasattr(result, "images") and result.images:
                images.extend(result.images)
            if hasattr(result, "tables") and result.tables:
                tables.extend(result.tables)

        if doc_type != DocumentType.UNKNOWN and current_metadata is not None:
            current_metadata.doc_type = doc_type

        return PreprocessedDocument(
            content=current_content,
            metadata=current_metadata,
            raw_content=content,
            images=images,
            tables=tables,
            processing_time=time.monotonic() - start,
        )

    async def process(
        self,
        content: str,
        doc_type: DocumentType = DocumentType.UNKNOWN,
        **kwargs: Any,
    ) -> PreprocessedDocument:
        """Backward-compatible alias for :meth:`preprocess`."""
        return await self.preprocess(content, doc_type=doc_type, **kwargs)

    async def process_batch(
        self,
        documents: list[tuple[str, DocumentType]],
        **kwargs: Any,
    ) -> list[PreprocessedDocument]:
        """Process multiple documents in parallel.

        Args:
            documents: List of (content, doc_type) tuples.
            **kwargs: Additional processing parameters.

        Returns:
            List of preprocessed documents.

        Raises:
            Exception: The first exception raised by any document,
                re-raised after all documents have been attempted.
        """
        tasks = [
            self.process(content, doc_type, **kwargs) for content, doc_type in documents
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        processed = []
        for result in results:
            if isinstance(result, BaseException):
                raise result
            processed.append(result)
        return processed


async def preprocess_document(
    content: str,
    doc_type: DocumentType = DocumentType.UNKNOWN,
    extract_tables: bool = True,
    enrich_metadata: bool = True,
    ocr_enabled: bool = False,
    **kwargs: Any,
) -> PreprocessedDocument:
    """Run the default preprocessing pipeline over a document.

    Args:
        content: Document content.
        doc_type: Known document type (UNKNOWN lets preprocessors detect).
        extract_tables: Run the :class:`TableExtractor`.
        enrich_metadata: Run the :class:`MetadataEnricher`.
        ocr_enabled: Run the :class:`OCRPreprocessor` first (raises
            ``NotImplementedError`` until a real OCR backend is integrated).
        **kwargs: Extra parameters forwarded to every preprocessor.

    Returns:
        Preprocessed document.
    """
    preprocessors: list[AbstractPreprocessor] = []
    if ocr_enabled:
        preprocessors.append(OCRPreprocessor())
    if extract_tables:
        preprocessors.append(TableExtractor())
    if enrich_metadata:
        preprocessors.append(MetadataEnricher())

    pipeline = PreprocessingPipeline(preprocessors)
    return await pipeline.preprocess(content, doc_type=doc_type, **kwargs)
