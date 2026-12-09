"""Round-65 pins: context compressors (token limit / semantic dedup / registry).

The core compression strategies were untested (only the llmlingua2
strategy handler had pins).  The audit found three defects, all fixed
and pinned here:

- ``TokenLimitCompressor.end_ratio`` was used unvalidated — a ratio
  above 1.0 made ``start_tokens`` negative, and negative character
  slices select from the END of the text, silently inverting the
  head/tail split.  The ratio is now clamped to [0, 1].
- The head/tail stitching had no overlap guard: if the two windows
  overlap (possible under any non-4-chars/token estimator), the
  duplicated content could make the "compressed" output LONGER than
  the input.  Overlap now falls back to plain head truncation.
- ``SemanticDeduplicationCompressor.preserve_first`` was accepted but
  never used — a dead parameter promising keep-last semantics that
  never happened.  ``preserve_first=False`` now keeps the latest
  occurrence of each similarity group (original relative order
  preserved).

Also removed: a dead duplicate of ``compress_context`` (and its
docstring) in ``base.py`` — the canonical export lives in
``compress.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.ai.rag.context_compression import (
    CompressionStrategy,
    SemanticDeduplicationCompressor,
    TokenLimitCompressor,
    compress_context,
)
from quadkit.ai.rag.context_compression.strategy_registry import (
    CompressionStrategyRegistry,
)
from quadkit.ai.rag.context_compression.types import CompressionResult


class TestTokenLimitCompressor:
    async def test_within_limit_unchanged(self) -> None:
        compressor = TokenLimitCompressor(max_tokens=100)
        result = await compressor.compress("short text")
        assert result.compressed_text == "short text"
        assert result.compression_ratio == 1.0
        assert result.strategy == CompressionStrategy.TOKEN_LIMIT

    async def test_head_only_truncation(self) -> None:
        text = "word " * 400  # 500 tokens
        result = await TokenLimitCompressor(max_tokens=100).compress(text)
        assert result.compressed_tokens <= result.original_tokens
        assert result.compression_ratio < 1.0
        assert result.compressed_text.startswith(text[:400])
        assert "[...]" not in result.compressed_text

    async def test_head_and_tail_preserved(self) -> None:
        head = "alpha " * 100
        tail = "omega " * 100
        text = head + "middle " * 200 + tail
        result = await TokenLimitCompressor(
            max_tokens=100, preserve_end=True, end_ratio=0.5
        ).compress(text)
        assert result.compressed_text.startswith("alpha")
        assert result.compressed_text.rstrip().endswith("omega")
        assert "[...]" in result.compressed_text

    async def test_end_ratio_clamped_into_unit_interval(self) -> None:
        """Regression: end_ratio > 1 made start_tokens negative and the
        negative slice selected from the END of the text."""
        assert TokenLimitCompressor(end_ratio=1.5).end_ratio == 1.0
        assert TokenLimitCompressor(end_ratio=-0.3).end_ratio == 0.0

    async def test_out_of_range_ratio_still_compresses_safely(self) -> None:
        """With the clamp, an out-of-range ratio degrades to a sane
        split instead of inverting it."""
        text = "word " * 400
        result = await TokenLimitCompressor(
            max_tokens=100, preserve_end=True, end_ratio=1.5
        ).compress(text)
        # end_ratio clamped to 1.0 -> empty head, full tail, no overlap.
        assert result.compressed_tokens <= result.original_tokens
        assert result.compressed_text.rstrip().endswith("word")

    async def test_overlapping_windows_fall_back_to_head_truncation(self) -> None:
        """Regression: when the head/tail windows overlap, stitching
        them duplicates content and 'compression' can INCREASE the
        token count.  The guard must fall back to head truncation.

        The default estimator is 4 chars/token (which makes overlap
        unreachable); a 2-chars/token estimator reproduces the
        condition, exercising the guard's invariant.
        """
        compressor = TokenLimitCompressor(
            max_tokens=300, preserve_end=True, end_ratio=0.2
        )
        # 2-chars/token estimator: text = 500 "tokens" > 300, but the
        # head/tail windows (1200 chars) exceed the 1000-char text.
        compressor._estimate_tokens = lambda t: len(t) // 2  # type: ignore[method-assign]
        text = "x" * 1000
        result = await compressor.compress(text)
        assert "[...]" not in result.compressed_text
        # Without the guard, the stitched (overlapping) windows would
        # be 1208 chars = 604 "tokens" — LONGER than the 500-token
        # original.  The guard falls back to head truncation (here the
        # full text), so no bloat.
        assert result.compressed_text == text
        assert result.compressed_tokens == result.original_tokens

    async def test_empty_context(self) -> None:
        result = await TokenLimitCompressor(max_tokens=10).compress("")
        assert result.compressed_text == ""
        assert result.compression_ratio == 1.0

    async def test_list_context_normalized(self) -> None:
        result = await TokenLimitCompressor(max_tokens=1000).compress(
            ["part one.", "part two."]
        )
        assert result.original_text == "part one.\n\npart two."


class TestSemanticDeduplicationCompressor:
    _TEXT = "The cat sat on the mat. The cat sat on a mat. The dog ran fast."

    async def test_duplicates_removed_preserving_first(self) -> None:
        result = await SemanticDeduplicationCompressor().compress(self._TEXT)
        assert "on the mat" in result.compressed_text  # first kept
        assert "on a mat" not in result.compressed_text
        assert "The dog ran fast." in result.compressed_text
        assert result.metadata["removed_duplicates"] == 1

    async def test_preserve_first_false_keeps_latest_occurrence(self) -> None:
        """Regression: preserve_first was a dead parameter — both
        settings produced identical output."""
        result = await SemanticDeduplicationCompressor(
            preserve_first=False
        ).compress(self._TEXT)
        assert "on a mat" in result.compressed_text  # last kept
        assert "on the mat" not in result.compressed_text
        assert "The dog ran fast." in result.compressed_text

    async def test_preserve_first_false_keeps_original_order(self) -> None:
        # Duplicates differ only by stopwords so fingerprints match:
        # pos0/pos2 -> "cat sat.", pos1/pos4 -> "dog ran.", pos3 unique.
        text = "The cat sat. The dog ran. A cat sat. The bird flew. A dog ran."
        result = await SemanticDeduplicationCompressor(
            preserve_first=False
        ).compress(text)
        # Latest occurrences are pos2, pos3, pos4 — original relative
        # order must be preserved (interior separators dropped by
        # the sentence split; the last sentence keeps its period).
        assert result.compressed_text == "A cat sat The bird flew A dog ran."

    async def test_terminal_punctuation_does_not_prevent_match(self) -> None:
        """Regression: the fingerprint kept the trailing period, so
        'dog ran.' never matched 'dog ran' and duplicates at sentence
        boundaries survived dedup."""
        result = await SemanticDeduplicationCompressor().compress(
            "The dog ran. The dog ran."
        )
        assert result.metadata["removed_duplicates"] == 1
        assert result.compressed_text.count("dog ran") == 1

    async def test_threshold_controls_similarity(self) -> None:
        # Fingerprints share 5 of 6 words (Jaccard ~0.83):
        # high threshold keeps both, low threshold dedups.
        text = (
            "Machine learning models learn data. "
            "Machine learning models learn data fast."
        )
        strict = await SemanticDeduplicationCompressor(
            similarity_threshold=0.99
        ).compress(text)
        assert strict.metadata["removed_duplicates"] == 0
        lax = await SemanticDeduplicationCompressor(
            similarity_threshold=0.5
        ).compress(text)
        assert lax.metadata["removed_duplicates"] == 1

    async def test_unique_sentences_untouched(self) -> None:
        text = "Alpha beta. Gamma delta. Epsilon zeta."
        result = await SemanticDeduplicationCompressor().compress(text)
        assert result.metadata["removed_duplicates"] == 0
        # Split/join drops interior sentence separators.
        assert result.compressed_text == "Alpha beta Gamma delta Epsilon zeta."

    async def test_list_context(self) -> None:
        result = await SemanticDeduplicationCompressor().compress(
            ["The cat sat. The cat sat. The dog ran."]
        )
        assert result.metadata["removed_duplicates"] == 1


class TestCompressionRegistry:
    async def test_compress_context_extractive_default(self) -> None:
        text = " ".join(f"Sentence number {i} here." for i in range(20))
        result = await compress_context(text, query="Sentence number one here.")
        assert isinstance(result, CompressionResult)
        assert result.strategy == CompressionStrategy.EXTRACTIVE
        assert result.compressed_tokens <= result.original_tokens

    async def test_unknown_strategy_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown compression strategy"):
            await compress_context("text", strategy="nonexistent")

    async def test_abstractive_requires_llm_client(self) -> None:
        with pytest.raises(ValueError, match="llm_client"):
            await compress_context(
                "text", strategy=CompressionStrategy.ABSTRACTIVE
            )

    async def test_hybrid_requires_compressors(self) -> None:
        with pytest.raises(ValueError, match="compressors"):
            await compress_context("text", strategy=CompressionStrategy.HYBRID)

    async def test_custom_handler_takes_precedence(self) -> None:
        registry = CompressionStrategyRegistry.with_defaults()

        class _Marker:
            def can_handle(self, strategy: Any) -> bool:
                return strategy == CompressionStrategy.TOKEN_LIMIT

            async def create_and_compress(
                self, strategy: Any, context: Any, query: Any, kwargs: dict[str, Any]
            ) -> Any:
                result = await TokenLimitCompressor(**kwargs).compress(
                    context, query=query
                )
                result.metadata["marker"] = "custom"
                return result

        registry.register(_Marker())
        result = await registry.compress(
            CompressionStrategy.TOKEN_LIMIT, "word " * 40, None, {"max_tokens": 100}
        )
        assert result.metadata["marker"] == "custom"
