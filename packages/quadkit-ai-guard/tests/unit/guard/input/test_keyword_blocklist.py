"""Unit tests for the operator word-blocklist guard."""

from __future__ import annotations

import pytest

from quadkit.ai.guard.input.keywords import KeywordBlocklistGuard, match_terms, normalize_terms
from quadkit.ai.guard.pipeline.guard_pipeline import GuardPipeline
from quadkit.ai.guard.pipeline.result import GuardAction


class TestNormalizeTerms:
    def test_strips_drops_blanks_and_dedupes_case_insensitively(self) -> None:
        assert normalize_terms(["  Spam  ", "", "   ", "spam", "Eggs"]) == ("Spam", "Eggs")

    def test_ignores_non_strings(self) -> None:
        assert normalize_terms(["ok", None, 7]) == ("ok",)  # type: ignore[list-item]

    def test_empty(self) -> None:
        assert normalize_terms([]) == ()


class TestMatchTerms:
    def test_case_insensitive_substring_match(self) -> None:
        assert match_terms("Please SPAM me", ["spam"]) == ["spam"]

    def test_hits_are_ordered_by_first_occurrence(self) -> None:
        hits = match_terms("eggs before spam", ["spam", "eggs"])
        assert hits == ["eggs", "spam"]

    def test_each_term_is_reported_once(self) -> None:
        assert match_terms("spam spam spam", ["spam"]) == ["spam"]

    def test_alternative_spellings_collapse(self) -> None:
        """``Spam`` and ``spam`` are one term — the later duplicate is dropped."""
        assert match_terms("spam", ["spam", "Spam"]) == ["spam"]

    def test_no_match_and_empty_inputs(self) -> None:
        assert match_terms("clean text", ["spam"]) == []
        assert match_terms("", ["spam"]) == []
        assert match_terms("spam", []) == []

    def test_unicode_terms_match(self) -> None:
        assert match_terms("a ЗАПРЕТ here", ["запрет"]) == ["запрет"]


class TestKeywordBlocklistGuard:
    @pytest.mark.asyncio
    async def test_blocks_and_names_the_matches(self) -> None:
        guard = KeywordBlocklistGuard(terms_provider=lambda: ["spam", "eggs"])
        result = await guard.check("I like eggs and spam")
        verdict = result.unwrap()
        assert verdict.passed is False
        assert verdict.action == GuardAction.BLOCK
        assert verdict.details["matches"] == ["eggs", "spam"]
        assert verdict.details["reason"] == "user sensitive words detected: eggs, spam"

    @pytest.mark.asyncio
    async def test_allows_clean_content(self) -> None:
        guard = KeywordBlocklistGuard(terms_provider=lambda: ["spam"])
        verdict = (await guard.check("a clean prompt")).unwrap()
        assert verdict.passed is True
        assert verdict.action == GuardAction.PASS
        assert verdict.details["terms_count"] == 1

    @pytest.mark.asyncio
    async def test_empty_list_allows_everything(self) -> None:
        """An operator who has not configured terms changes no behavior."""
        guard = KeywordBlocklistGuard(terms_provider=list)
        assert (await guard.check("spam")).unwrap().passed is True

    @pytest.mark.asyncio
    async def test_disabled_provider_short_circuits(self) -> None:
        guard = KeywordBlocklistGuard(terms_provider=lambda: ["spam"], enabled_provider=lambda: False)
        assert (await guard.check("spam")).unwrap().passed is True

    @pytest.mark.asyncio
    async def test_warn_action_reports_without_blocking(self) -> None:
        guard = KeywordBlocklistGuard(terms_provider=lambda: ["spam"], action="warn")
        verdict = (await guard.check("spam")).unwrap()
        assert verdict.passed is True
        assert verdict.action == GuardAction.WARN

    @pytest.mark.asyncio
    async def test_provider_is_read_per_check(self) -> None:
        """A hot settings update takes effect on the next check."""
        terms: list[str] = []
        guard = KeywordBlocklistGuard(terms_provider=lambda: terms)
        assert (await guard.check("spam")).unwrap().passed is True
        terms.append("spam")
        assert (await guard.check("spam")).unwrap().passed is False
        terms.clear()
        assert (await guard.check("spam")).unwrap().passed is True

    @pytest.mark.asyncio
    async def test_pipeline_stops_at_the_block_and_keeps_the_reason(self) -> None:
        """Composition: the guard blocks inside a real pipeline, redaction order holds."""
        guard = KeywordBlocklistGuard(terms_provider=lambda: ["spam"])
        pipeline = GuardPipeline(input_guards=[guard])
        aggregate = (await pipeline.check_input("spam spam")).unwrap()
        assert aggregate.blocked is True
        assert aggregate.results[0].guard_name == "sensitive_words"
        assert "user sensitive words detected: spam" in aggregate.results[0].details["reason"]
