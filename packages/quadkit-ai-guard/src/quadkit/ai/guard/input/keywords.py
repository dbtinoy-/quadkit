"""Operator word-blocklist input guard.

Some deployments have to reject prompts that contain terms the operator
blacklisted (new-api's "sensitive words"). This guard is that check, expressed
as an input guard so it composes with the others and inherits the pipeline's
ordering, redaction chaining, and fail-open behavior.

The term list is read through a provider on every check, so a settings change
takes effect on the next request without rebuilding the pipeline. The provider
returns the *effective* list — a deployment that turns moderation off (or does
not check prompts) simply returns no terms, and the guard allows everything.

Matching is case-insensitive substring matching on the whole content, which is
what new-api's matcher does. The scan lowercases the haystack once and then uses
``str.find`` per term: that runs in C and beats a pure-Python Aho–Corasick
automaton for the list sizes an operator console produces (new-api uses a Go
automaton library, so the note is about implementation, not behavior).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.ai.guard.input.base import AbstractInputGuard
from quadkit.ai.guard.pipeline.result import GuardCheckResult
from quadkit.contracts.ai.guards import GuardResultProtocol
from quadkit.result import Ok, Result

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from quadkit.contracts.ai.exceptions import GuardError


def normalize_terms(terms: Iterable[Any]) -> tuple[str, ...]:
    """Clean an operator term list into the form the matcher expects.

    Terms are stripped, blanks dropped, and duplicates removed
    case-insensitively — the first spelling of a term wins, so the operator's
    casing survives into the message the caller sees.

    Args:
        terms: Raw terms (any iterable; non-string elements are dropped).

    Returns:
        The deduplicated terms in input order.
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        if not isinstance(raw, str):
            continue
        term = raw.strip()
        if not term:
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(term)
    return tuple(cleaned)


def match_terms(text: str, terms: Iterable[str]) -> list[str]:
    """Return the terms found in *text*, ordered by where they first appear.

    Args:
        text: Content to scan.
        terms: Terms to look for (case-insensitive).

    Returns:
        Matching terms, each at most once, in first-occurrence order.
    """
    if not text:
        return []
    haystack = text.lower()
    found: list[tuple[int, int, str]] = []
    for index, term in enumerate(terms):
        position = haystack.find(term.lower())
        if position >= 0:
            found.append((position, index, term))
    if not found:
        return []
    found.sort(key=lambda hit: (hit[0], hit[1]))
    seen: set[str] = set()
    hits: list[str] = []
    for _, _, term in found:
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        hits.append(term)
    return hits


class KeywordBlocklistGuard(AbstractInputGuard):
    """Block input containing any term from an operator-managed list.

    Args:
        terms_provider: Returns the currently effective terms. Called once per
            check, so a hot settings update is picked up without rebuilding the
            guard.
        action: ``"block"`` (default) or ``"warn"`` when a term matches.
        name: Guard name reported in results (defaults to ``sensitive_words``).
        enabled_provider: Optional second check — when it returns ``False`` the
            guard allows everything, letting a deployment keep the list while
            pausing enforcement.

    Example::

        terms: list[str] = []
        guard = KeywordBlocklistGuard(terms_provider=lambda: terms)
        terms.append("forbidden")            # takes effect on the next check
        result = await guard.check("a forbidden word")
        assert not result.unwrap().passed
    """

    def __init__(
        self,
        terms_provider: Callable[[], Sequence[str]],
        *,
        action: str = "block",
        name: str = "sensitive_words",
        enabled_provider: Callable[[], bool] | None = None,
    ) -> None:
        """Initialise the guard.

        Args:
            terms_provider: Callable returning the effective terms.
            action: ``"block"`` or ``"warn"``.
            name: Guard name used in results and logs.
            enabled_provider: Optional callable gating enforcement entirely.
        """
        super().__init__(action=action)
        self._terms_provider = terms_provider
        self._enabled_provider = enabled_provider
        self._name = name
        self._cache_key: tuple[str, ...] | None = None
        self._cache: tuple[tuple[str, str], ...] = ()

    @property
    def name(self) -> str:
        """Guard identifier reported in results."""
        return self._name

    def _effective_terms(self) -> tuple[tuple[str, str], ...]:
        """Return ``(term, lowercase_term)`` pairs, rebuilding only on change."""
        if self._enabled_provider is not None and not self._enabled_provider():
            return ()
        raw = tuple(self._terms_provider())
        if raw != self._cache_key:
            self._cache_key = raw
            self._cache = tuple((term, term.lower()) for term in normalize_terms(raw))
        return self._cache

    async def check(
        self,
        content: str,
        *,
        messages: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Result[GuardResultProtocol, GuardError]:
        """Check *content* against the operator's term list.

        Args:
            content: Input text to scan.
            messages: Unused — present for protocol compatibility.
            metadata: Unused — present for protocol compatibility.

        Returns:
            PASS when no term matches (including an empty list); BLOCK (or WARN
            when configured) naming the terms that did.
        """
        del messages, metadata
        terms = self._effective_terms()
        if not terms or not content:
            return Ok(GuardCheckResult.allow(self.name, terms_count=len(terms)))

        haystack = content.lower()
        hits: list[tuple[int, int, str]] = []
        for index, (term, needle) in enumerate(terms):
            position = haystack.find(needle)
            if position >= 0:
                hits.append((position, index, term))
        if not hits:
            return Ok(GuardCheckResult.allow(self.name, terms_count=len(terms)))

        hits.sort(key=lambda hit: (hit[0], hit[1]))
        matches: list[str] = []
        seen: set[str] = set()
        for _, _, term in hits:
            key = term.lower()
            if key in seen:
                continue
            seen.add(key)
            matches.append(term)

        reason = f"user sensitive words detected: {', '.join(matches)}"
        details: dict[str, Any] = {
            "matches": matches,
            "match_count": len(matches),
            "terms_count": len(terms),
        }
        if self._action == "warn":
            return Ok(GuardCheckResult.warn(self.name, reason=reason, **details))
        return Ok(GuardCheckResult.block(self.name, reason=reason, **details))


__all__ = [
    "KeywordBlocklistGuard",
    "match_terms",
    "normalize_terms",
]
