"""Round-63 pins: citation formatters (year extraction, numbering, footnotes).

``citations/_formatters.py`` formats every RAG response's inline
citations and bibliography.  The audit found three defects, all fixed
and pinned here:

- **Inline markers and bibliography entries disagreed.**  Inline
  markers use per-occurrence ``citation_number`` while the
  bibliography numbered sources by list position — with sources
  cited out of order (or cited more than once), ``[N]`` in the text
  pointed at a *different source's* bibliography entry.  Sources are
  now numbered by their first citation number in both places, with
  uncited sources following in list order.
- **Prose dates mangled into garbage years**: ``"June 2023"[:4]``
  produced ``"June"`` in author-year/APA output.  A 4-digit-year
  extraction now handles ISO and prose dates alike.
- **Negative footnote numbers wrapped the superscript table**:
  ``superscripts[-1]`` rendered "⁹".  The table is now used only for
  ``0 <= num < 10``; everything else uses the caret form.
"""

from __future__ import annotations

from quadkit.ai.rag.citations._formatters import (
    APACitationFormatter,
    AuthorYearCitationFormatter,
    FootnoteCitationFormatter,
    NumericCitationFormatter,
)
from quadkit.ai.rag.citations._models import (
    Citation,
    CitationStyle,
    CitedResponse,
    Source,
    SourceType,
)
from quadkit.ai.rag.citations._tracker import CitationTracker


def _src(sid: str, title: str = "", author: str = "") -> Source:
    return Source(id=sid, content="content", title=title, author=author)


class TestYearExtraction:
    def test_iso_date(self) -> None:
        fmt = AuthorYearCitationFormatter()
        src = _src("s1", author="Smith")
        src.publication_date = "2023-06-15"
        assert fmt.format_citation(Citation(source_id="s1", text_span="x"), src) == (
            " (Smith, 2023)"
        )

    def test_prose_date_extracts_year(self) -> None:
        """Regression: 'June 2023'[:4] == 'June'."""
        fmt = AuthorYearCitationFormatter()
        src = _src("s1", author="Smith")
        src.publication_date = "June 2023"
        assert fmt.format_citation(Citation(source_id="s1", text_span="x"), src) == (
            " (Smith, 2023)"
        )

    def test_apapa_prose_date_extracts_year(self) -> None:
        fmt = APACitationFormatter()
        src = _src("s1", author="Smith")
        src.publication_date = "c. 2023"
        assert fmt.format_citation(Citation(source_id="s1", text_span="x"), src) == (
            " (Smith, 2023)"
        )

    def test_no_year_keeps_raw_value(self) -> None:
        fmt = AuthorYearCitationFormatter()
        src = _src("s1", author="Smith")
        src.publication_date = "undated"
        assert "(Smith, undated)" in fmt.format_citation(
            Citation(source_id="s1", text_span="x"), src
        )

    def test_missing_date_is_n_d(self) -> None:
        fmt = AuthorYearCitationFormatter()
        src = _src("s1", author="Smith")
        assert fmt.format_citation(Citation(source_id="s1", text_span="x"), src) == (
            " (Smith, n.d.)"
        )

    def test_bibliography_entry_uses_extracted_year(self) -> None:
        fmt = AuthorYearCitationFormatter()
        src = _src("s1", title="T", author="Smith")
        src.publication_date = "March 2021"
        assert "Smith (2021)." in fmt.format_bibliography_entry(src)


class TestFootnoteFormatter:
    def test_single_digit_superscript(self) -> None:
        fmt = FootnoteCitationFormatter()
        cit = Citation(source_id="s1", text_span="x", citation_number=7)
        assert fmt.format_citation(cit, _src("s1")) == "⁷"

    def test_negative_number_uses_caret_form(self) -> None:
        """Regression: superscripts[-1] == '⁹' — a negative index into
        the table rendered the wrong digit."""
        fmt = FootnoteCitationFormatter()
        cit = Citation(source_id="s1", text_span="x", citation_number=-1)
        assert fmt.format_citation(cit, _src("s1")) == "^-1"

    def test_two_digit_uses_caret_form(self) -> None:
        fmt = FootnoteCitationFormatter()
        cit = Citation(source_id="s1", text_span="x", citation_number=12)
        assert fmt.format_citation(cit, _src("s1")) == "^12"


def _response(
    text: str,
    sources: list[Source],
    citations: list[Citation],
) -> CitedResponse:
    return CitedResponse(
        text=text,
        sources=sources,
        citations=citations,
        citation_style=CitationStyle.NUMERIC,
    )


class TestNumberingConsistency:
    def test_out_of_order_citations_match_bibliography(self) -> None:
        """Regression: bibliography numbered by source list position
        while inline markers used citation order — [1] in the text
        pointed at the wrong source."""
        a = _src("a", title="Ay")
        b = _src("b", title="Bee")
        # B is cited first (number 1), A second (number 2) — but A was
        # added to the sources list first.
        citations = [
            Citation(source_id="b", text_span="B1", start_char=0, end_char=2, citation_number=1),
            Citation(source_id="a", text_span="A1", start_char=3, end_char=5, citation_number=2),
        ]
        resp = _response("B1 A1", [a, b], citations)
        formatted = NumericCitationFormatter().format_response(resp)
        text_part, bib = formatted.split("\n\nReferences:\n", 1)
        assert text_part == "B1[1] A1[2]"
        bee_line = next(line for line in bib.splitlines() if "Bee" in line)
        ay_line = next(line for line in bib.splitlines() if "Ay" in line)
        assert bee_line.startswith("[1]")
        assert ay_line.startswith("[2]")

    def test_repeated_source_citations_share_first_number(self) -> None:
        """A source cited twice must not carry its second occurrence's
        number — the old behaviour let [3] appear inline while the
        bibliography had no entry [3] for it."""
        a = _src("a", title="Ay")
        b = _src("b", title="Bee")
        citations = [
            Citation(source_id="a", text_span="A1", start_char=0, end_char=2, citation_number=1),
            Citation(source_id="b", text_span="B1", start_char=3, end_char=5, citation_number=2),
            Citation(source_id="a", text_span="A2", start_char=7, end_char=9, citation_number=3),
        ]
        resp = _response("A1 B1 A2", [a, b], citations)
        formatted = NumericCitationFormatter().format_response(resp)
        text_part, _ = formatted.split("\n\nReferences:\n", 1)
        assert text_part == "A1[1] B1[2] A2[1]"

    def test_uncited_sources_follow_cited_ones(self) -> None:
        a = _src("a", title="Ay")
        b = _src("b", title="Bee")
        c = _src("c", title="Cee")
        citations = [
            Citation(source_id="a", text_span="x", citation_number=2),
            Citation(source_id="c", text_span="y", citation_number=1),
        ]
        bib = NumericCitationFormatter().format_bibliography([a, b, c], citations)
        lines = bib.splitlines()
        assert lines[0].startswith("References:")
        assert lines[1].startswith('[1] "Cee"')
        assert lines[2].startswith('[2] "Ay"')
        assert lines[3].startswith('[3] "Bee"')

    def test_bibliography_without_citations_keeps_list_order(self) -> None:
        """Backward compatibility: no citations -> plain list order."""
        a = _src("a", title="Ay")
        b = _src("b", title="Bee")
        bib = NumericCitationFormatter().format_bibliography([a, b])
        lines = bib.splitlines()
        assert lines[1].startswith('[1] "Ay"')
        assert lines[2].startswith('[2] "Bee"')

    def test_citation_numbers_are_optional(self) -> None:
        """Manually built citations without numbers must not crash and
        fall back to the formatter default (1)."""
        a = _src("a", title="Ay")
        citations = [Citation(source_id="a", text_span="x", start_char=0, end_char=1)]
        resp = _response("xx", [a], citations)
        formatted = NumericCitationFormatter().format_response(resp)
        assert "x[1]" in formatted.split("\n\nReferences:\n", 1)[0]

    def test_tracker_out_of_order_citations(self) -> None:
        """Integration: tracker assigns numbers in citation order; the
        formatted output must stay consistent regardless of source
        insertion order."""
        tracker = CitationTracker(CitationStyle.NUMERIC)
        tracker.add_source(_src("a", title="Ay"))
        tracker.add_source(_src("b", title="Bee"))
        tracker.add_citation("b", "bee span", start_char=0, end_char=8)
        tracker.add_citation("a", "ay span", start_char=9, end_char=16)
        resp = tracker.create_cited_response("bee span ay span")
        formatted = tracker.format_response(resp)
        text_part, bib = formatted.split("\n\nReferences:\n", 1)
        assert text_part == "bee span[1] ay span[2]"
        bee_line = next(line for line in bib.splitlines() if "Bee" in line)
        assert bee_line.startswith("[1]")


class TestInsertionPositions:
    def test_multiple_markers_preserve_text_order(self) -> None:
        a = _src("a", title="Ay")
        b = _src("b", title="Bee")
        citations = [
            Citation(source_id="a", text_span="x", start_char=0, end_char=5, citation_number=1),
            Citation(source_id="b", text_span="y", start_char=16, end_char=22, citation_number=2),
        ]
        resp = _response("hello world and beyond", [a, b], citations)
        formatted = NumericCitationFormatter().format_response(resp)
        text_part = formatted.split("\n\nReferences:\n", 1)[0]
        # Markers inserted at end_char; original text order preserved.
        assert text_part == "hello[1] world and beyond[2]"

    def test_citation_without_span_is_not_inserted(self) -> None:
        a = _src("a", title="Ay")
        citations = [Citation(source_id="a", text_span="x")]
        resp = _response("plain", [a], citations)
        formatted = NumericCitationFormatter().format_response(resp)
        assert formatted.startswith("plain\n\nReferences:")

    def test_unknown_source_id_is_skipped(self) -> None:
        a = _src("a", title="Ay")
        citations = [
            Citation(source_id="ghost", text_span="x", start_char=0, end_char=5, citation_number=1),
        ]
        resp = _response("hello", [a], citations)
        formatted = NumericCitationFormatter().format_response(resp)
        assert formatted.startswith("hello\n\nReferences:")


def test_source_type_web_page_entry() -> None:
    src = Source(
        id="s1", content="x", source_type=SourceType.WEB_PAGE,
        author="A", title="T", url="http://a.com",
    )
    entry = APACitationFormatter().format_bibliography_entry(src)
    assert "Retrieved from http://a.com" in entry
