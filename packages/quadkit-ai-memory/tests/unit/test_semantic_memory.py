"""Unit tests for SemanticMemoryStore, FactStore, and EntityExtractor."""

from __future__ import annotations

from helpers import make_entry
import pytest

from quadkit.ai.memory.exceptions import FactExtractionError
from quadkit.ai.memory.semantic.entity_extractor import EntityExtractor
from quadkit.ai.memory.semantic.fact_store import FactStore
from quadkit.ai.memory.semantic.store import SemanticMemoryStore


class TestFactStore:
    def test_add_and_query(self) -> None:
        store = FactStore()
        fid = store.add("o1", "alice", "is", "developer")
        facts = store.query_by_subject("o1", "alice")
        assert len(facts) == 1
        assert facts[0]["id"] == fid
        assert facts[0]["predicate"] == "is"

    def test_query_prefix_match(self) -> None:
        store = FactStore()
        store.add("o1", "alice smith", "has", "python skills")
        store.add("o1", "bob", "is", "designer")
        matches = store.query_by_subject("o1", "alice")
        assert len(matches) == 1

    def test_get_entity_facts_subject_and_object(self) -> None:
        store = FactStore()
        store.add("o1", "alice", "works at", "acme corp")
        store.add("o1", "bob", "works at", "alice inc")
        facts = store.get_entity_facts("o1", "alice")
        assert len(facts) == 2

    def test_update_confidence(self) -> None:
        store = FactStore()
        fid = store.add("o1", "alice", "is", "admin", confidence=0.5)
        store.update_confidence("o1", fid, 0.9)
        facts = store.query_by_subject("o1", "alice")
        assert facts[0]["confidence"] == pytest.approx(0.9)

    def test_delete(self) -> None:
        store = FactStore()
        fid = store.add("o1", "alice", "is", "developer")
        store.delete("o1", fid)
        assert store.query_by_subject("o1", "alice") == []

    def test_clear(self) -> None:
        store = FactStore()
        store.add("o1", "a", "b", "c")
        store.clear()
        assert len(store) == 0


class TestEntityExtractor:
    @pytest.mark.asyncio
    async def test_heuristic_extract_is_pattern(self) -> None:
        extractor = EntityExtractor()
        entry = make_entry("Alice is a developer. Bob has python skills.")
        triples = await extractor.extract(entry)
        subjects = [t[0] for t in triples]
        assert "alice" in subjects

    @pytest.mark.asyncio
    async def test_custom_fn_used(self) -> None:
        from unittest.mock import AsyncMock

        custom = AsyncMock(return_value=[("foo", "is", "bar")])
        extractor = EntityExtractor(extract_fn=custom)
        entry = make_entry("some content")
        triples = await extractor.extract(entry)
        assert triples == [("foo", "is", "bar")]

    @pytest.mark.asyncio
    async def test_extraction_failure_omits_entry_id_and_source_error(self) -> None:
        from unittest.mock import AsyncMock

        secret = "private extraction error at /srv/private/tenant-8"
        custom = AsyncMock(side_effect=RuntimeError(secret))
        extractor = EntityExtractor(extract_fn=custom)
        entry = make_entry("private memory content")

        with pytest.raises(FactExtractionError) as raised:
            await extractor.extract(entry)

        assert "RuntimeError" in str(raised.value)
        assert entry.id not in str(raised.value)
        assert secret not in str(raised.value)
        assert raised.value.__cause__ is None


class TestSemanticMemoryStore:
    @pytest.mark.asyncio
    async def test_store_and_query_fact(self) -> None:
        store = SemanticMemoryStore()
        fid = await store.store_fact("o1", "alice", "is", "developer", confidence=0.9)
        facts = await store.query_facts("o1", "alice")
        assert len(facts) == 1

    @pytest.mark.asyncio
    async def test_min_confidence_filter(self) -> None:
        store = SemanticMemoryStore(min_confidence=0.7)
        await store.store_fact("o1", "alice", "is", "developer", confidence=0.5)
        facts = await store.query_facts("o1", "alice")
        assert facts == []

    @pytest.mark.asyncio
    async def test_update_fact(self) -> None:
        store = SemanticMemoryStore()
        fid = await store.store_fact("o1", "alice", "is", "admin", confidence=0.3)
        await store.update_fact("o1", fid, 0.95)
        facts = await store.query_facts("o1", "alice")
        assert facts[0]["confidence"] == pytest.approx(0.95)

    @pytest.mark.asyncio
    async def test_max_facts_per_entity_enforced(self) -> None:
        store = SemanticMemoryStore(max_facts_per_entity=2)
        await store.store_fact("o1", "alice", "is", "dev1", confidence=0.5)
        await store.store_fact("o1", "alice", "is", "dev2", confidence=0.6)
        await store.store_fact("o1", "alice", "is", "dev3", confidence=0.9)
        # Only 2 facts should remain (lowest-confidence evicted)
        facts = await store.query_facts("o1", "alice")
        assert len(facts) <= 2

    @pytest.mark.asyncio
    async def test_ingest_with_extractor(self) -> None:
        extractor = EntityExtractor()
        store = SemanticMemoryStore(extractor=extractor)
        entry = make_entry("Alice is a developer. Bob has python skills.")
        count = await store.ingest(entry)
        assert count > 0

    @pytest.mark.asyncio
    async def test_ingest_no_extractor_returns_zero(self) -> None:
        store = SemanticMemoryStore()
        count = await store.ingest(make_entry("something"))
        assert count == 0

    @pytest.mark.asyncio
    async def test_owner_isolation(self) -> None:
        store = SemanticMemoryStore()
        await store.store_fact("o1", "alice", "is", "developer", confidence=0.9)
        await store.store_fact("o2", "alice", "is", "attacker", confidence=0.9)

        o1_facts = await store.query_facts("o1", "alice")
        o2_facts = await store.query_facts("o2", "alice")

        assert len(o1_facts) == 1
        assert o1_facts[0]["object_"] == "developer"
        assert len(o2_facts) == 1
        assert o2_facts[0]["object_"] == "attacker"
