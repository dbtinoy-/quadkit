"""Unit tests for the document preprocessing package.

Covers TableExtractor (extraction + table-to-reference replacement),
MetadataEnricher (word-boundary language detection, char count),
PreprocessingPipeline (preprocess/process, processing_time, doc_type,
metadata merge guards, batch), the preprocess_document convenience,
ExtractedTable.to_csv quoting, and model/interface hygiene.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.ai.rag.preprocessing import (
    MetadataEnricher,
    OCRPreprocessor,
    PreprocessingPipeline,
    TableExtractor,
    preprocess_document,
)
from quadkit.ai.rag.preprocessing.base import AbstractPreprocessor
from quadkit.ai.rag.preprocessing.document import PreprocessedDocument
from quadkit.ai.rag.preprocessing.types import DocumentType

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakePreprocessor(AbstractPreprocessor):
    """Preprocessor returning fixed content/metadata (or raising)."""

    def __init__(
        self,
        content: str = "replaced",
        metadata: Any = None,
        error: Exception | None = None,
    ) -> None:
        super().__init__("fake")
        self._content = content
        self._metadata = metadata
        self._error = error

    async def preprocess(self, content: str, **kwargs: Any) -> PreprocessedDocument:
        if self._error is not None:
            raise self._error
        return PreprocessedDocument(content=self._content, metadata=self._metadata)


_MD_TABLE = """# Doc

Intro text.

| Name | Age |
|------|-----|
| Alice | 30 |

Outro text.
"""

_HTML_TABLE = """<html><body>
<table class="grid">
  <tr><th>Tool</th><th>Use</th></tr>
  <tr><td>Python</td><td>Code</td></tr>
</table>
</body></html>
"""


# ---------------------------------------------------------------------------
# TableExtractor — replacement + extraction correctness
# ---------------------------------------------------------------------------


class TestTableExtractorReplacement:
    """Extracted tables are replaced in the text with references."""

    @pytest.mark.asyncio
    async def test_markdown_table_replaced_with_reference(self) -> None:
        result = await TableExtractor().preprocess(_MD_TABLE)

        assert len(result.tables) == 1
        assert "[Table 1: Untitled]" in result.content
        # The pipe lines are gone from the processed content...
        assert "| Name | Age |" not in result.content
        assert "| Alice | 30 |" not in result.content
        # ...but preserved in the raw content and the surrounding text.
        assert "| Name | Age |" in result.raw_content
        assert "Intro text." in result.content
        assert "Outro text." in result.content

    @pytest.mark.asyncio
    async def test_html_table_replaced_with_reference(self) -> None:
        result = await TableExtractor().preprocess(_HTML_TABLE)

        assert len(result.tables) == 1
        assert "[Table 1: Untitled]" in result.content
        assert "<table" not in result.content.lower()
        assert '<table class="grid">' in result.raw_content

    @pytest.mark.asyncio
    async def test_multiple_markdown_tables_numbered_in_order(self) -> None:
        content = (
            "| A | B |\n|---|---|\n| 1 | 2 |\n\nmid text\n\n"
            "| C | D |\n|---|---|\n| 3 | 4 |\n"
        )
        result = await TableExtractor().preprocess(content)

        assert len(result.tables) == 2
        assert result.content.index("[Table 1:") < result.content.index("[Table 2:")
        assert "mid text" in result.content

    @pytest.mark.asyncio
    async def test_no_tables_content_unchanged(self) -> None:
        content = "Just plain text without any tables."
        result = await TableExtractor().preprocess(content)

        assert result.tables == []
        assert result.content == content
        assert result.raw_content == content


class TestTableExtraction:
    """Table parsing, ids, separators, and document-type detection."""

    @pytest.mark.asyncio
    async def test_table_ids_unique_across_formats(self) -> None:
        content = (
            "| M1 | M2 |\n|---|---|\n| a | b |\n\n"
            "<html><table><tr><th>H</th></tr><tr><td>x</td></tr></table></html>\n"
        )
        result = await TableExtractor().preprocess(content)

        assert len(result.tables) == 2
        assert [t.table_id for t in result.tables] == ["table_0", "table_1"]

    @pytest.mark.asyncio
    async def test_pipe_lines_without_separator_are_not_a_table(self) -> None:
        content = "line one\n| a | b |\n| c | d |\nline four"
        result = await TableExtractor().preprocess(content)

        assert result.tables == []
        assert result.content == content

    @pytest.mark.asyncio
    async def test_separator_column_count_mismatch_rejected(self) -> None:
        content = "| a | b |\n|---|\n| c | d |\n"
        result = await TableExtractor().preprocess(content)

        assert result.tables == []

    @pytest.mark.asyncio
    async def test_headers_and_rows_parsed(self) -> None:
        result = await TableExtractor().preprocess(_MD_TABLE)
        table = result.tables[0]

        assert table.headers == ["Name", "Age"]
        assert table.rows == [["Alice", "30"]]
        assert table.format.value == "markdown"

    @pytest.mark.asyncio
    async def test_document_type_html_with_attributes(self) -> None:
        result = await TableExtractor().preprocess(_HTML_TABLE)
        assert result.metadata.doc_type == DocumentType.HTML

    @pytest.mark.asyncio
    async def test_document_type_markdown_and_text(self) -> None:
        md = await TableExtractor().preprocess("| a |\n|---|\n| b |\n")
        assert md.metadata.doc_type == DocumentType.MARKDOWN
        txt = await TableExtractor().preprocess("plain words only")
        assert txt.metadata.doc_type == DocumentType.TEXT

    @pytest.mark.asyncio
    async def test_word_count_uses_processed_text(self) -> None:
        result = await TableExtractor().preprocess(_MD_TABLE)
        # Table cells no longer count toward the word count.
        assert "Alice" not in result.content
        assert result.metadata.word_count > 0


# ---------------------------------------------------------------------------
# MetadataEnricher
# ---------------------------------------------------------------------------


class TestMetadataEnricher:
    """Enricher heuristics — language boundaries and char count."""

    @pytest.mark.asyncio
    async def test_language_detection_uses_word_boundaries(self) -> None:
        # "other" and "islands" contain "the"/"is" as substrings —
        # they must NOT count as English markers.
        result = await MetadataEnricher().preprocess("Other islands abound.")
        assert result.metadata.language == "unknown"

    @pytest.mark.asyncio
    async def test_language_detection_positive(self) -> None:
        result = await MetadataEnricher().preprocess("The quick fox is fast.")
        assert result.metadata.language == "en"

    @pytest.mark.asyncio
    async def test_char_count_populated(self) -> None:
        content = "hello world"
        result = await MetadataEnricher().preprocess(content)
        assert result.metadata.char_count == len(content)
        assert result.metadata.word_count == 2

    @pytest.mark.asyncio
    async def test_title_from_markdown_and_html(self) -> None:
        md = await MetadataEnricher().preprocess("# The Title\n\nBody.")
        assert md.metadata.title == "The Title"
        html = await MetadataEnricher().preprocess("<title>Web Title</title>body")
        assert html.metadata.title == "Web Title"


# ---------------------------------------------------------------------------
# PreprocessingPipeline
# ---------------------------------------------------------------------------


class TestPreprocessingPipeline:
    """preprocess/process semantics, timing, doc_type, and merge guards."""

    @pytest.mark.asyncio
    async def test_empty_pipeline_sets_processing_time(self) -> None:
        pipeline = PreprocessingPipeline()
        result = await pipeline.preprocess("test content")

        assert result.content == "test content"
        assert result.raw_content == "test content"
        assert result.processing_time is not None
        assert result.processing_time >= 0

    @pytest.mark.asyncio
    async def test_process_is_alias_for_preprocess(self) -> None:
        pipeline = PreprocessingPipeline([MetadataEnricher()])
        via_process = await pipeline.process("# T\n\nContent here.")
        via_preprocess = await pipeline.preprocess("# T\n\nContent here.")

        assert via_process.metadata.title == "T"
        assert via_preprocess.metadata.title == "T"
        assert via_process.processing_time is not None

    @pytest.mark.asyncio
    async def test_explicit_doc_type_overrides_detection(self) -> None:
        pipeline = PreprocessingPipeline([TableExtractor()])

        detected = await pipeline.preprocess("| a |\n|---|\n| b |\n")
        assert detected.metadata.doc_type == DocumentType.MARKDOWN

        overridden = await pipeline.preprocess(
            "| a |\n|---|\n| b |\n", doc_type=DocumentType.PDF
        )
        assert overridden.metadata.doc_type == DocumentType.PDF

    @pytest.mark.asyncio
    async def test_metadata_merges_across_preprocessors(self) -> None:
        pipeline = PreprocessingPipeline([TableExtractor(), MetadataEnricher()])
        result = await pipeline.preprocess("# Doc\n\n| a |\n|---|\n| b |\n\ntext.")

        assert len(result.tables) == 1
        assert result.metadata.title == "Doc"
        assert result.metadata.doc_type == DocumentType.MARKDOWN

    @pytest.mark.asyncio
    async def test_none_metadata_from_later_preprocessor_is_guarded(self) -> None:
        pipeline = PreprocessingPipeline(
            [MetadataEnricher(), _FakePreprocessor(metadata=None)]
        )
        result = await pipeline.preprocess("# T\n\nContent.")

        # Must not raise (merge(None)), and the earlier metadata survives.
        assert result.metadata.title == "T"
        assert result.content == "replaced"

    @pytest.mark.asyncio
    async def test_process_batch_preserves_order(self) -> None:
        pipeline = PreprocessingPipeline([MetadataEnricher()])
        docs = [
            ("# One\n\nBody one.", DocumentType.UNKNOWN),
            ("# Two\n\nBody two.", DocumentType.UNKNOWN),
        ]
        results = await pipeline.process_batch(docs)

        assert [r.metadata.title for r in results] == ["One", "Two"]

    @pytest.mark.asyncio
    async def test_process_batch_reraises_document_error(self) -> None:
        pipeline = PreprocessingPipeline(
            [_FakePreprocessor(error=ValueError("bad doc"))]
        )
        with pytest.raises(ValueError, match="bad doc"):
            await pipeline.process_batch([("x", DocumentType.UNKNOWN)])


# ---------------------------------------------------------------------------
# preprocess_document convenience
# ---------------------------------------------------------------------------


class TestPreprocessDocument:
    """The package-level convenience function."""

    @pytest.mark.asyncio
    async def test_defaults_extract_and_enrich(self) -> None:
        result = await preprocess_document(_MD_TABLE)

        assert len(result.tables) == 1
        assert result.metadata.title == "Doc"
        assert result.metadata.word_count > 0
        assert result.processing_time is not None

    @pytest.mark.asyncio
    async def test_flags_disable_stages(self) -> None:
        no_tables = await preprocess_document(_MD_TABLE, extract_tables=False)
        assert no_tables.tables == []

        no_enrich = await preprocess_document("# T\n\nBody.", enrich_metadata=False)
        assert no_enrich.metadata.title is None

    @pytest.mark.asyncio
    async def test_ocr_enabled_raises_not_implemented(self) -> None:
        with pytest.raises(
            NotImplementedError, match="OCR preprocessing is not natively implemented"
        ):
            await preprocess_document("image_data", ocr_enabled=True)


# ---------------------------------------------------------------------------
# Models and interface hygiene
# ---------------------------------------------------------------------------


class TestModels:
    """ExtractedTable CSV quoting and PreprocessedDocument sync."""

    def test_to_csv_quotes_cells_with_commas(self) -> None:
        from quadkit.ai.rag.preprocessing.types import ExtractedTable

        table = ExtractedTable(
            table_id="t",
            page_number=0,
            headers=["Name, Role", "Note"],
            rows=[["a,b", "c d"]],
        )
        csv_text = table.to_csv()
        assert '"Name, Role"' in csv_text
        assert '"a,b"' in csv_text
        assert "c d" in csv_text

    def test_to_csv_simple_cells_unquoted(self) -> None:
        from quadkit.ai.rag.preprocessing.types import ExtractedTable

        table = ExtractedTable(
            table_id="t",
            page_number=0,
            headers=["Name", "Age"],
            rows=[["Alice", "30"]],
        )
        assert "Name,Age" in table.to_csv()
        assert "Alice,30" in table.to_csv()

    def test_preprocessed_document_text_content_sync(self) -> None:
        from_text = PreprocessedDocument(text="hello")
        assert from_text.content == "hello"
        from_content = PreprocessedDocument(content="world")
        assert from_content.text == "world"


class TestInterfaceHygiene:
    """No dead runtime surface left behind."""

    def test_base_has_no_runtime_fake_document_class(self) -> None:
        import quadkit.ai.rag.preprocessing.base as base_mod

        # The old `else:` branch defined a fake PreprocessedDocument class
        # at runtime; it must be gone (TYPE_CHECKING-only import).
        assert not hasattr(base_mod, "PreprocessedDocument")

    @pytest.mark.asyncio
    async def test_ocr_stub_contract(self) -> None:
        with pytest.raises(NotImplementedError):
            await OCRPreprocessor(language="fra").preprocess("img")
