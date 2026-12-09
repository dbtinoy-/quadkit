"""Unit tests for the structured loaders (JSON/CSV), the loader registry,
and the pdf compatibility shim.

Covers record/chunk mapping, zero-content record skipping, missing
trailing CSV fields, batch_size validation, and the registry's
optional-dependency gating (the documented promise).
"""

from __future__ import annotations

import importlib.util
from typing import Any

import pytest

from quadkit.ai.rag.loaders.core import PDFLoader as CorePDFLoader
from quadkit.ai.rag.loaders.registry import (
    LoaderRegistry,
    SmartLoader,
    UnsupportedFormatError,
    build_default_registry,
)
from quadkit.ai.rag.loaders.structured import CSVLoader, JSONLoader
from quadkit.ai.rag.types import RAGError

# ---------------------------------------------------------------------------
# JSONLoader
# ---------------------------------------------------------------------------


class TestJSONLoader:
    @pytest.mark.asyncio
    async def test_json_array_one_chunk_per_element(self, tmp_path: Any) -> None:
        path = tmp_path / "records.json"
        path.write_text('[{"a": 1}, {"b": 2}]', encoding="utf-8")

        chunks = await JSONLoader().load(path)

        assert len(chunks) == 2
        assert chunks[0].text == '{"a":1}'
        assert chunks[1].chunk_index == 1
        assert chunks[0].metadata["type"] == "json"
        assert chunks[0].metadata["record_index"] == 0

    @pytest.mark.asyncio
    async def test_json_array_of_strings_uses_raw_text(self, tmp_path: Any) -> None:
        path = tmp_path / "strings.json"
        path.write_text('["first", "second"]', encoding="utf-8")

        chunks = await JSONLoader().load(path)

        assert [c.text for c in chunks] == ["first", "second"]

    @pytest.mark.asyncio
    async def test_json_object_single_chunk(self, tmp_path: Any) -> None:
        path = tmp_path / "obj.json"
        path.write_text('{"a": 1}', encoding="utf-8")

        chunks = await JSONLoader().load(path)

        assert len(chunks) == 1
        assert chunks[0].text == '{"a":1}'
        assert chunks[0].metadata["type"] == "json"

    @pytest.mark.asyncio
    async def test_jsonl_skips_blank_lines(self, tmp_path: Any) -> None:
        path = tmp_path / "records.jsonl"
        path.write_text('{"a": 1}\n\n{"b": 2}\n', encoding="utf-8")

        chunks = await JSONLoader().load(path)

        assert len(chunks) == 2
        assert [c.metadata["record_index"] for c in chunks] == [0, 1]
        assert chunks[1].chunk_index == 1
        assert chunks[0].metadata["type"] == "jsonl"

    @pytest.mark.asyncio
    async def test_text_key_extraction(self, tmp_path: Any) -> None:
        path = tmp_path / "records.json"
        path.write_text('[{"body": "text one", "id": 1}]', encoding="utf-8")

        chunks = await JSONLoader(text_key="body").load(path)

        assert chunks[0].text == "text one"
        assert chunks[0].metadata["id"] == 1
        assert "body" not in chunks[0].metadata
        assert chunks[0].metadata["record_index"] == 0

    @pytest.mark.asyncio
    async def test_text_key_missing_record_skipped(self, tmp_path: Any) -> None:
        """A record without the selected text field must not produce a
        zero-content chunk; indices stay sequential, record_index keeps
        the true file position."""
        path = tmp_path / "records.json"
        path.write_text(
            '[{"body": "one", "id": 1}, {"id": 2}, {"body": "three", "id": 3}]',
            encoding="utf-8",
        )

        chunks = await JSONLoader(text_key="body").load(path)

        assert [c.text for c in chunks] == ["one", "three"]
        assert [c.chunk_index for c in chunks] == [0, 1]
        assert [c.metadata["record_index"] for c in chunks] == [0, 2]

    @pytest.mark.asyncio
    async def test_empty_string_record_skipped(self, tmp_path: Any) -> None:
        path = tmp_path / "strings.json"
        path.write_text('["", "ok"]', encoding="utf-8")

        chunks = await JSONLoader().load(path)

        assert [c.text for c in chunks] == ["ok"]
        assert chunks[0].chunk_index == 0
        assert chunks[0].metadata["record_index"] == 1

    @pytest.mark.asyncio
    async def test_invalid_json_raises(self, tmp_path: Any) -> None:
        path = tmp_path / "bad.json"
        path.write_text("{not json", encoding="utf-8")

        with pytest.raises(RAGError, match="Failed to parse JSON file"):
            await JSONLoader().load(path)

    @pytest.mark.asyncio
    async def test_missing_file_raises(self, tmp_path: Any) -> None:
        with pytest.raises(RAGError, match="Failed to read JSON file"):
            await JSONLoader().load(tmp_path / "nope.json")


# ---------------------------------------------------------------------------
# CSVLoader
# ---------------------------------------------------------------------------


class TestCSVLoader:
    @pytest.mark.asyncio
    async def test_one_chunk_per_row(self, tmp_path: Any) -> None:
        path = tmp_path / "data.csv"
        path.write_text("name,age\nAlice,30\nBob,25\n", encoding="utf-8")

        chunks = await CSVLoader().load(path)

        assert len(chunks) == 2
        assert chunks[0].text == "name: Alice age: 30"
        assert chunks[1].chunk_index == 1
        assert chunks[0].metadata["type"] == "csv"
        assert chunks[0].metadata["row_start"] == 0
        assert chunks[0].metadata["row_end"] == 0
        assert chunks[1].metadata["row_end"] == 1

    @pytest.mark.asyncio
    async def test_batching_with_partial_flush(self, tmp_path: Any) -> None:
        path = tmp_path / "data.csv"
        path.write_text("n\nr0\nr1\nr2\nr3\nr4\n", encoding="utf-8")

        chunks = await CSVLoader(batch_size=2).load(path)

        assert len(chunks) == 3
        assert chunks[0].text == "n: r0\nn: r1"
        assert (chunks[0].metadata["row_start"], chunks[0].metadata["row_end"]) == (
            0,
            1,
        )
        assert (chunks[1].metadata["row_start"], chunks[1].metadata["row_end"]) == (
            2,
            3,
        )
        # partial final batch
        assert chunks[2].text == "n: r4"
        assert (chunks[2].metadata["row_start"], chunks[2].metadata["row_end"]) == (
            4,
            4,
        )
        assert [c.chunk_index for c in chunks] == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_text_columns_filter(self, tmp_path: Any) -> None:
        path = tmp_path / "data.csv"
        path.write_text("a,b,c\n1,2,3\n", encoding="utf-8")

        chunks = await CSVLoader(text_columns=["a", "c"]).load(path)

        assert chunks[0].text == "a: 1 c: 3"

    @pytest.mark.asyncio
    async def test_short_row_missing_field_no_none_leak(self, tmp_path: Any) -> None:
        """DictReader yields None for missing trailing fields — the
        literal string 'None' must not leak into chunk text."""
        path = tmp_path / "data.csv"
        path.write_text("name,age,city\nAlice,30\nBob,25,Manila\n", encoding="utf-8")

        chunks = await CSVLoader().load(path)

        assert chunks[0].text == "name: Alice age: 30"
        assert "None" not in chunks[0].text
        assert chunks[1].text == "name: Bob age: 25 city: Manila"

    def test_batch_size_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="batch_size"):
            CSVLoader(batch_size=0)
        with pytest.raises(ValueError, match="batch_size"):
            CSVLoader(batch_size=-1)

    @pytest.mark.asyncio
    async def test_header_only_no_chunks(self, tmp_path: Any) -> None:
        path = tmp_path / "empty.csv"
        path.write_text("a,b\n", encoding="utf-8")

        assert await CSVLoader().load(path) == []

    @pytest.mark.asyncio
    async def test_tsv_delimiter(self, tmp_path: Any) -> None:
        path = tmp_path / "data.tsv"
        path.write_text("a\tb\n1\t2\n", encoding="utf-8")

        chunks = await CSVLoader(delimiter="\t").load(path)

        assert chunks[0].text == "a: 1 b: 2"

    @pytest.mark.asyncio
    async def test_csv_error_raises(self, tmp_path: Any) -> None:
        import csv as _csv

        path = tmp_path / "huge.csv"
        path.write_text(f"a,b\n{'x' * 50},2\n", encoding="utf-8")
        old_limit = _csv.field_size_limit()
        _csv.field_size_limit(10)
        try:
            with pytest.raises(RAGError, match="Failed to parse CSV file"):
                await CSVLoader().load(path)
        finally:
            _csv.field_size_limit(old_limit)


# ---------------------------------------------------------------------------
# LoaderRegistry / SmartLoader
# ---------------------------------------------------------------------------


class _RecordingLoader:
    def __init__(self) -> None:
        self.loaded: list[Any] = []

    async def load(self, source: str, **kwargs: Any) -> list[Any]:
        self.loaded.append((source, kwargs))
        return []


class TestLoaderRegistry:
    def test_get_loader_by_extension_case_insensitive(self) -> None:
        registry = LoaderRegistry()
        loader = _RecordingLoader()
        registry.register([".txt"], loader)

        assert registry.get_loader("file.txt") is loader
        assert registry.get_loader("FILE.TXT") is loader
        assert registry.get_loader("file.unknown") is None

    def test_get_loader_url_schemes(self) -> None:
        registry = LoaderRegistry()
        loader = _RecordingLoader()
        registry.register(["url"], loader)

        assert registry.get_loader("http://example.com/x") is loader
        assert registry.get_loader("https://example.com/x") is loader
        assert registry.get_loader("ftp://example.com/x") is None

    @pytest.mark.asyncio
    async def test_load_passes_through(self, tmp_path: Any) -> None:
        registry = LoaderRegistry()
        loader = _RecordingLoader()
        registry.register([".txt"], loader)
        path = tmp_path / "x.txt"

        await registry.load(path, extra=1)

        # the original source object (str | Path) is passed through
        assert loader.loaded == [(path, {"extra": 1})]

    @pytest.mark.asyncio
    async def test_load_unregistered_raises_unsupported(self, tmp_path: Any) -> None:
        registry = LoaderRegistry()

        with pytest.raises(UnsupportedFormatError):
            await registry.load(tmp_path / "x.thing")

    @pytest.mark.asyncio
    async def test_unsupported_format_error_shape(self, tmp_path: Any) -> None:
        err = UnsupportedFormatError(str(tmp_path / "x.thing"))

        assert err.source == str(tmp_path / "x.thing")
        assert "x.thing" in str(err)


class TestSmartLoader:
    def test_default_registry_lazy(self) -> None:
        smart = SmartLoader()

        assert isinstance(smart.registry, LoaderRegistry)
        # same instance on second access
        assert smart.registry is smart.registry

    def test_custom_registry_used(self) -> None:
        registry = LoaderRegistry()
        smart = SmartLoader(registry=registry)

        assert smart.registry is registry

    @pytest.mark.asyncio
    async def test_load_delegates(self) -> None:
        registry = LoaderRegistry()
        registry.register([".txt"], _RecordingLoader())
        smart = SmartLoader(registry=registry)

        assert await smart.load("whatever.txt") == []


class TestBuildDefaultRegistry:
    def test_optional_deps_gated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Registration must honor the documented promise: loaders whose
        optional dependency is missing are skipped (the constructors
        import lazily, so only probing the import can decide)."""
        monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
        registry = build_default_registry()

        assert registry.get_loader("x.txt") is not None
        assert registry.get_loader("x.csv") is not None
        assert registry.get_loader("x.json") is not None
        assert registry.get_loader("x.eml") is not None
        assert registry.get_loader("x.py") is not None
        # optional deps all missing → skipped
        assert registry.get_loader("x.html") is None
        assert registry.get_loader("https://example.com") is None
        assert registry.get_loader("x.pdf") is None
        assert registry.get_loader("x.docx") is None
        assert registry.get_loader("x.xlsx") is None

    def test_all_deps_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
        registry = build_default_registry()

        assert registry.get_loader("x.html") is not None
        assert registry.get_loader("https://example.com") is not None
        assert registry.get_loader("x.pdf") is not None
        assert registry.get_loader("x.docx") is not None
        assert registry.get_loader("x.xlsx") is not None


# ---------------------------------------------------------------------------
# pdf compatibility shim
# ---------------------------------------------------------------------------


class TestPdfCompatShim:
    def test_reexports_core_pdfloader(self) -> None:
        from quadkit.ai.rag.loaders.pdf import PDFLoader

        assert PDFLoader is CorePDFLoader


__all__ = [
    "TestBuildDefaultRegistry",
    "TestCSVLoader",
    "TestJSONLoader",
    "TestLoaderRegistry",
    "TestPDFCompatShim",
    "TestSmartLoader",
]
