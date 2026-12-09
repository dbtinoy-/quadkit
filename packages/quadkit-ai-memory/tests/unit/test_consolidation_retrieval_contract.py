"""Deterministic consolidation/retrieval contract regressions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from quadkit.ai.memory.backends.in_memory import InMemoryMemoryBackend
from quadkit.ai.memory.consolidation.consolidator import MemoryConsolidator
from quadkit.ai.memory.consolidation.strategies import DeduplicationStrategy
from quadkit.ai.memory.retrieval.retriever import MemoryRetriever
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery


def _entry(
    entry_id: str, content: str, *, age_hours: float = 0.0, importance: float = 0.5
) -> MemoryEntry:
    return MemoryEntry(
        id=entry_id,
        owner_id="owner-1",
        content=content,
        role="user",
        timestamp=datetime.now(UTC) - timedelta(hours=age_hours),
        importance=importance,
    )


def test_deduplication_is_deterministic_for_near_duplicates() -> None:
    entries = [
        _entry("1", "hello world from quadkit memory"),
        _entry("2", "hello world from quadkit memory"),
        _entry("3", "completely different content"),
    ]

    kept, dupes = DeduplicationStrategy(similarity_threshold=0.85).deduplicate(entries)

    assert [e.id for e in kept] == ["1", "3"]
    assert [e.id for e in dupes] == ["2"]


@pytest.mark.asyncio
async def test_consolidator_prunes_low_importance_and_reports_counts() -> None:
    consolidator = MemoryConsolidator()
    entries = [
        _entry("keep", "useful fact", importance=0.9),
        _entry("drop", "low value", importance=0.01),
    ]

    result = await consolidator.consolidate(entries)

    assert result.entries_processed == 2
    assert result.entries_pruned >= 1


@pytest.mark.asyncio
async def test_retriever_dedupes_by_entry_id_across_sources() -> None:
    source_a = InMemoryMemoryBackend()
    source_b = InMemoryMemoryBackend()
    shared = _entry("shared", "shared memory")
    await source_a.store(shared)
    await source_b.store(shared)
    await source_a.store(_entry("a-only", "alpha"))

    retriever = MemoryRetriever(sources=[source_a, source_b])
    results = await retriever.retrieve(
        MemoryQuery(owner_id="owner-1", query="shared", top_k=10)
    )

    ids = [r.entry.id for r in results]
    assert ids.count("shared") == 1
    assert "a-only" in ids
