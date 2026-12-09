"""
Table extractor for extracting structured tables from documents.

Note: This is a simplified implementation. In production,
integrate with libraries like camelot, tabula, or deep learning models.
"""

from __future__ import annotations

import re
from typing import Any

from quadkit.ai.rag.preprocessing.base import AbstractPreprocessor
from quadkit.ai.rag.preprocessing.document import PreprocessedDocument
from quadkit.ai.rag.preprocessing.types import (
    DocumentMetadata,
    DocumentType,
    ExtractedTable,
    TableFormat,
)

_HTML_TABLE_PATTERN = re.compile(
    r"<table[^>]*>(.*?)</table>", re.DOTALL | re.IGNORECASE
)
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_SEPARATOR_CELL = re.compile(r":?-+:?")


class TableExtractor(AbstractPreprocessor):
    """Table extractor for extracting structured tables from documents.

    Note: This is a simplified implementation. In production,
    integrate with libraries like camelot, tabula, or deep learning models.
    """

    def __init__(self, table_format: TableFormat = TableFormat.MARKDOWN):
        """Initialize table extractor.

        Args:
            table_format: Format for extracted tables.
        """
        super().__init__("table_extractor")
        self.table_format = table_format

    async def preprocess(
        self,
        content: str,
        **kwargs: Any,
    ) -> PreprocessedDocument:
        """Extract tables from document.

        Args:
            content: Document content (HTML, Markdown, or text).
            **kwargs: Additional parameters.

        Returns:
            Preprocessed document with extracted tables. The table source
            is replaced in the text with a ``[Table N: caption]`` reference.
        """
        markdown_tables, markdown_spans = self._extract_markdown_tables(content)
        html_tables, html_spans = self._extract_html_tables(
            content, id_offset=len(markdown_tables)
        )
        tables = markdown_tables + html_tables

        processed_text = self._replace_tables_with_references(
            content,
            tables,
            self._table_char_spans(
                content, markdown_tables, markdown_spans, html_tables, html_spans
            ),
        )

        metadata = DocumentMetadata(
            doc_type=self._detect_document_type(content),
            word_count=len(processed_text.split()),
        )

        return PreprocessedDocument(
            content=processed_text,
            metadata=metadata,
            tables=tables,
            raw_content=content,
        )

    def _extract_markdown_tables(
        self,
        content: str,
    ) -> tuple[list[ExtractedTable], list[tuple[int, int]]]:
        """Extract tables from Markdown content.

        Args:
            content: Markdown content.

        Returns:
            Tuple of (tables, line spans) where each span is an inclusive
            (start_line, end_line) pair for the table's source lines.
        """
        tables: list[ExtractedTable] = []
        spans: list[tuple[int, int]] = []

        lines = content.split("\n")
        i = 0
        table_id = 0

        while i < len(lines):
            line = lines[i].strip()

            # Check if line looks like a table row
            if line.startswith("|") and line.endswith("|"):
                start = i
                # Collect all consecutive table lines
                while i < len(lines):
                    next_line = lines[i].strip()
                    if next_line.startswith("|") and next_line.endswith("|"):
                        i += 1
                    else:
                        break
                end = i - 1

                block = lines[start : end + 1]
                if self._is_markdown_table_block(block):
                    table = self._parse_markdown_table(block, table_id)
                    if table:
                        tables.append(table)
                        spans.append((start, end))
                        table_id += 1
            else:
                i += 1

        return tables, spans

    @staticmethod
    def _is_markdown_table_block(lines: list[str]) -> bool:
        """Check that a pipe-line block is a real Markdown table.

        A table requires a header row followed by a separator row whose
        cells are ``---``/``:---``/``---:``/``:---:`` and whose column
        count matches the header.
        """
        if len(lines) < 2:
            return False

        headers = [c.strip() for c in lines[0].strip().strip("|").split("|")]
        separator = lines[1].strip().strip("|")
        if not separator:
            return False

        sep_cells = [c.strip() for c in separator.split("|")]
        if len(sep_cells) != len(headers):
            return False

        return all(_SEPARATOR_CELL.fullmatch(cell) for cell in sep_cells)

    def _parse_markdown_table(
        self,
        lines: list[str],
        table_id: int,
    ) -> ExtractedTable | None:
        """Parse Markdown table from lines.

        Args:
            lines: Table lines.
            table_id: Table identifier.

        Returns:
            Extracted table or None.
        """
        if len(lines) < 2:
            return None

        # Parse headers
        header_line = lines[0].strip("|").strip()
        headers = list(map(str.strip, header_line.split("|")))

        # Skip separator line (line 1)
        # Parse rows
        rows = []
        for line in lines[2:]:
            row_line = line.strip("|").strip()
            row = list(map(str.strip, row_line.split("|")))
            if len(row) == len(headers):  # Valid row
                rows.append(row)

        return ExtractedTable(
            table_id=f"table_{table_id}",
            page_number=0,  # Unknown for text content
            headers=headers,
            rows=rows,
            format=TableFormat.MARKDOWN,
        )

    def _extract_html_tables(
        self,
        content: str,
        id_offset: int = 0,
    ) -> tuple[list[ExtractedTable], list[tuple[int, int]]]:
        """Extract tables from HTML content.

        Args:
            content: HTML content.
            id_offset: Offset for table ids (Markdown tables are numbered
                first, so ids stay unique across both formats).

        Returns:
            Tuple of (tables, char spans) where each span is a
            (start, end) pair covering the ``<table>...</table>`` source.
        """
        tables: list[ExtractedTable] = []
        spans: list[tuple[int, int]] = []

        for i, match in enumerate(_HTML_TABLE_PATTERN.finditer(content)):
            table = self._parse_html_table(match.group(1), id_offset + i)
            if table:
                tables.append(table)
                spans.append((match.start(), match.end()))

        return tables, spans

    def _parse_html_table(
        self,
        html: str,
        table_id: int,
    ) -> ExtractedTable | None:
        """Parse HTML table.

        Args:
            html: HTML table content.
            table_id: Table identifier.

        Returns:
            Extracted table or None.
        """
        # Extract headers from <th> tags
        header_matches = re.findall(
            r"<th[^>]*>(.*?)</th>", html, re.DOTALL | re.IGNORECASE
        )
        headers = list(map(self._clean_html, header_matches))

        # Extract rows from <tr> tags
        row_matches = re.findall(
            r"<tr[^>]*>(.*?)</tr>", html, re.DOTALL | re.IGNORECASE
        )

        rows = []
        for row_html in row_matches:
            # Extract cells from <td> tags
            cell_matches = re.findall(
                r"<td[^>]*>(.*?)</td>", row_html, re.DOTALL | re.IGNORECASE
            )
            row = list(map(self._clean_html, cell_matches))
            if row:  # Valid row
                rows.append(row)

        if not headers or not rows:
            return None

        return ExtractedTable(
            table_id=f"table_{table_id}",
            page_number=0,  # Unknown for HTML content
            headers=headers,
            rows=rows,
            format=self.table_format,
        )

    def _table_char_spans(
        self,
        content: str,
        markdown_tables: list[ExtractedTable],
        markdown_spans: list[tuple[int, int]],
        html_tables: list[ExtractedTable],
        html_spans: list[tuple[int, int]],
    ) -> list[tuple[int, int, int]]:
        """Convert extraction spans to char offsets with merged table index.

        Returns:
            List of (start, end, table_index) where table_index is the
            position in the merged table list (Markdown first, then HTML).
        """
        lines = content.split("\n")
        char_spans: list[tuple[int, int, int]] = []

        for index, ((start, end), _table) in enumerate(
            zip(markdown_spans, markdown_tables, strict=False)
        ):
            cs, ce = self._line_range_to_char_range(lines, start, end)
            char_spans.append((cs, ce, index))

        for index, ((start, end), _table) in enumerate(
            zip(html_spans, html_tables, strict=False),
            start=len(markdown_tables),
        ):
            char_spans.append((start, end, index))

        return char_spans

    @staticmethod
    def _line_range_to_char_range(
        lines: list[str],
        start: int,
        end: int,
    ) -> tuple[int, int]:
        """Convert an inclusive line range to a char range in the content."""
        start_offset = sum(len(line) + 1 for line in lines[:start])
        end_offset = sum(len(line) + 1 for line in lines[: end + 1])
        return start_offset, end_offset

    def _replace_tables_with_references(
        self,
        content: str,
        tables: list[ExtractedTable],
        char_spans: list[tuple[int, int, int]],
    ) -> str:
        """Replace each table's source text with a ``[Table N: caption]`` reference."""
        if not char_spans:
            return content

        pieces: list[str] = []
        pos = 0
        for start, end, index in sorted(char_spans, key=lambda span: span[0]):
            if start < pos:  # Overlapping span (defensive; should not occur)
                continue
            table = tables[index]
            pieces.append(content[pos:start])
            pieces.append(f"[Table {index + 1}: {table.caption or 'Untitled'}]")
            pos = end
        pieces.append(content[pos:])
        return "".join(pieces)

    def _clean_html(self, html_text: str) -> str:
        """Clean HTML tags from text.

        Args:
            html_text: Text with HTML tags.

        Returns:
            Clean text.
        """
        return _HTML_TAG_PATTERN.sub("", html_text).strip()

    def _detect_document_type(self, content: str) -> DocumentType:
        """Detect document type from content.

        Args:
            content: Document content.

        Returns:
            Detected document type.
        """
        # "<table" with a following tag boundary — matches "<table>" and
        # "<table class=...>" but not tags like "<tableau>".
        if re.search(r"<table[\s>]", content, re.IGNORECASE):
            return DocumentType.HTML
        # A Markdown table row can appear anywhere in the document, not
        # just on the first line.
        for line in content.split("\n"):
            stripped = line.strip()
            if (
                len(stripped) > 1
                and stripped.startswith("|")
                and stripped.endswith("|")
            ):
                return DocumentType.MARKDOWN
        return DocumentType.TEXT
