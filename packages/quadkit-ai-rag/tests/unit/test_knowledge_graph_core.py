"""Unit tests for the in-memory knowledge graph core and extractors.

Covers `KnowledgeGraph` (CRUD, path finding, subgraphs, neighbors),
`KnowledgeGraphBuilder`, `GraphRAGIntegration`, and the LLM-backed
entity/relationship extractors (prompt shape, filtering, robustness).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.rag.exceptions import RAGError
from quadkit.ai.rag.knowledge_graph.core import (
    GraphRAGIntegration,
    KnowledgeGraph,
    KnowledgeGraphBuilder,
)
from quadkit.ai.rag.knowledge_graph.extractors import (
    EntityExtractor,
    RelationshipExtractor,
)
from quadkit.ai.rag.knowledge_graph.types import (
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
)
from quadkit.contracts.ai.llm import Role

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _completion(content: str) -> MagicMock:
    """Build a mock completion result (Ok) carrying *content*."""
    completion = MagicMock()
    completion.content = content
    result = MagicMock()
    result.is_err.return_value = False
    result.unwrap.return_value = completion
    return result


def _err_result(error: Exception) -> MagicMock:
    """Build a mock completion result (Err) carrying *error*."""
    result = MagicMock()
    result.is_err.return_value = True
    result.unwrap_err.return_value = error
    return result


def _llm_client(content: str) -> MagicMock:
    """Build a mock LLM client whose ``complete`` returns *content* JSON."""
    client = MagicMock()
    client.complete = AsyncMock(return_value=_completion(content))
    return client


def _triangle() -> KnowledgeGraph:
    """Graph: A -> B, A -> C, B -> C (all WORKS_AT, confidence 1.0)."""
    kg = KnowledgeGraph()
    for name in ("A", "B", "C"):
        kg._entities[name.lower()] = Entity(name=name, type=EntityType.PERSON)
    kg._relationships["a"].append(
        Relationship(source="A", target="B", type=RelationshipType.WORKS_AT)
    )
    kg._relationships["a"].append(
        Relationship(source="A", target="C", type=RelationshipType.WORKS_AT)
    )
    kg._relationships["b"].append(
        Relationship(source="B", target="C", type=RelationshipType.WORKS_AT)
    )
    for rel in list(kg._relationships["a"]) + list(kg._relationships["b"]):
        kg._reverse_relationships[rel.target.lower()].append(rel)
    return kg


# ---------------------------------------------------------------------------
# KnowledgeGraph — CRUD
# ---------------------------------------------------------------------------


class TestKnowledgeGraphCrud:
    """Entity/relationship storage and lookup."""

    @pytest.mark.asyncio
    async def test_entity_lookup_is_case_insensitive(self) -> None:
        kg = KnowledgeGraph()
        await kg.add_entity(Entity(name="Alice", type=EntityType.PERSON))
        assert (await kg.get_entity("ALICE")) is not None
        assert (await kg.get_entity("Alice")).name == "Alice"
        assert await kg.get_entity("nobody") is None

    @pytest.mark.asyncio
    async def test_get_entities_by_type(self) -> None:
        kg = KnowledgeGraph()
        await kg.add_entities(
            [
                Entity(name="Alice", type=EntityType.PERSON),
                Entity(name="Acme", type=EntityType.ORGANIZATION),
                Entity(name="Bob", type="PERSON"),
            ]
        )
        persons = await kg.get_entities_by_type(EntityType.PERSON)
        assert sorted(e.name for e in persons) == ["Alice", "Bob"]
        orgs = await kg.get_entities_by_type("ORGANIZATION")
        assert [e.name for e in orgs] == ["Acme"]

    @pytest.mark.asyncio
    async def test_relationships_and_stats(self) -> None:
        kg = KnowledgeGraph()
        await kg.add_entities(
            [
                Entity(name="A", type=EntityType.PERSON),
                Entity(name="B", type=EntityType.PERSON),
            ]
        )
        await kg.add_relationships(
            [
                Relationship(source="A", target="B", type=RelationshipType.WORKS_AT),
                Relationship(source="B", target="A", type=RelationshipType.RELATED_TO),
            ]
        )
        rels = await kg.get_all_relationships()
        assert len(rels) == 2

        stats = kg.get_stats()
        assert stats["total_entities"] == 2
        assert stats["total_relationships"] == 2
        assert stats["entity_counts"]["PERSON"] == 2
        assert stats["relationship_counts"]["WORKS_AT"] == 1
        assert stats["relationship_counts"]["RELATED_TO"] == 1
        assert len(kg) == 2
        assert "entities=2" in repr(kg)

    @pytest.mark.asyncio
    async def test_get_relationships_by_direction(self) -> None:
        kg = _triangle()
        out = await kg.get_relationships("A", "outgoing")
        assert {r.target for r in out} == {"B", "C"}
        incoming = await kg.get_relationships("C", "incoming")
        assert {r.source for r in incoming} == {"A", "B"}
        both = await kg.get_relationships("B", "both")
        assert {(r.source, r.target) for r in both} == {("B", "C"), ("A", "B")}


# ---------------------------------------------------------------------------
# KnowledgeGraph — path finding
# ---------------------------------------------------------------------------


class TestFindPath:
    """BFS shortest-path semantics, including the max_depth boundary."""

    @pytest.mark.asyncio
    async def test_direct_edge(self) -> None:
        kg = _triangle()
        path = await kg.find_path("A", "B")
        assert path is not None
        assert path.entities == ["A", "B"]
        assert path.length == 1
        assert path.score == 1.0

    @pytest.mark.asyncio
    async def test_path_at_exact_max_depth_is_found(self) -> None:
        """A path of exactly *max_depth* edges is a valid path."""
        # Chain A -> B -> C with NO direct A->C edge: the shortest path
        # is exactly 2 edges.
        kg = KnowledgeGraph()
        for name in ("A", "B", "C"):
            await kg.add_entity(Entity(name=name, type=EntityType.PERSON))
        await kg.add_relationships(
            [
                Relationship(source="A", target="B", type=RelationshipType.OTHER),
                Relationship(source="B", target="C", type=RelationshipType.OTHER),
            ]
        )

        at_limit = await kg.find_path("A", "C", max_depth=2)
        assert at_limit is not None
        assert at_limit.length == 2
        assert at_limit.entities == ["A", "B", "C"]

        # One hop short of the target: no path within the limit.
        assert await kg.find_path("A", "C", max_depth=1) is None

        # A direct edge is exactly 1 edge.
        triangle = _triangle()
        direct = await triangle.find_path("A", "B", max_depth=1)
        assert direct is not None
        assert direct.length == 1

    @pytest.mark.asyncio
    async def test_beyond_max_depth_is_none(self) -> None:
        kg = KnowledgeGraph()
        for name in ("A", "B", "C", "D"):
            await kg.add_entity(Entity(name=name, type=EntityType.PERSON))
        for s, t in (("A", "B"), ("B", "C"), ("C", "D")):
            await kg.add_relationship(
                Relationship(source=s, target=t, type=RelationshipType.OTHER)
            )
        assert await kg.find_path("A", "D", max_depth=2) is None
        found = await kg.find_path("A", "D", max_depth=3)
        assert found is not None
        assert found.length == 3

    @pytest.mark.asyncio
    async def test_unknown_endpoints(self) -> None:
        kg = _triangle()
        assert await kg.find_path("A", "Z") is None
        assert await kg.find_path("Z", "A") is None

    @pytest.mark.asyncio
    async def test_source_equals_target(self) -> None:
        kg = _triangle()
        path = await kg.find_path("A", "A")
        assert path is not None
        assert path.length == 0
        assert path.score == 1.0
        assert path.entities == ["A"]

    @pytest.mark.asyncio
    async def test_relationship_type_filter(self) -> None:
        kg = _triangle()
        filtered = await kg.find_path(
            "A", "C", relationship_types=[RelationshipType.LOCATED_IN]
        )
        assert filtered is None
        allowed = await kg.find_path("A", "C", relationship_types=["WORKS_AT"])
        assert allowed is not None


class TestFindAllPaths:
    """DFS enumeration, scoring order, and depth/cap boundaries."""

    @pytest.mark.asyncio
    async def test_includes_paths_at_exact_max_depth(self) -> None:
        kg = _triangle()
        paths = await kg.find_all_paths("A", "C", max_depth=2)
        lengths = {p.length for p in paths}
        assert lengths == {1, 2}

    @pytest.mark.asyncio
    async def test_sorted_by_score_descending(self) -> None:
        kg = KnowledgeGraph()
        for name in ("A", "B", "C"):
            await kg.add_entity(Entity(name=name, type=EntityType.PERSON))
        await kg.add_relationships(
            [
                Relationship(
                    source="A",
                    target="C",
                    type=RelationshipType.OTHER,
                    confidence=0.4,
                ),
                Relationship(
                    source="A",
                    target="B",
                    type=RelationshipType.OTHER,
                    confidence=0.9,
                ),
                Relationship(
                    source="B",
                    target="C",
                    type=RelationshipType.OTHER,
                    confidence=0.9,
                ),
            ]
        )
        paths = await kg.find_all_paths("A", "C")
        assert len(paths) == 2
        assert paths[0].length == 2  # 0.9 avg beats 0.4
        assert paths[1].length == 1

    @pytest.mark.asyncio
    async def test_max_paths_cap(self) -> None:
        kg = _triangle()
        paths = await kg.find_all_paths("A", "C", max_paths=1)
        assert len(paths) == 1

    @pytest.mark.asyncio
    async def test_unknown_endpoints(self) -> None:
        kg = _triangle()
        assert await kg.find_all_paths("A", "Z") == []
        assert await kg.find_all_paths("Z", "A") == []


# ---------------------------------------------------------------------------
# KnowledgeGraph — subgraphs and neighbors
# ---------------------------------------------------------------------------


class TestSubgraphAndNeighbors:
    """query_subgraph deduplication and deterministic neighbor order."""

    @pytest.mark.asyncio
    async def test_subgraph_has_no_duplicate_relationships(self) -> None:
        kg = _triangle()
        entities, rels = await kg.query_subgraph("A", depth=2)
        assert {e.name for e in entities} == {"A", "B", "C"}
        # 3 unique edges, each reported exactly once.
        assert len(rels) == 3
        assert len({id(r) for r in rels}) == 3
        pairs = {(r.source, r.target) for r in rels}
        assert pairs == {("A", "B"), ("A", "C"), ("B", "C")}

    @pytest.mark.asyncio
    async def test_subgraph_depth_limits_reach(self) -> None:
        kg = KnowledgeGraph()
        for name in ("A", "B", "C"):
            await kg.add_entity(Entity(name=name, type=EntityType.PERSON))
        await kg.add_relationships(
            [
                Relationship(source="A", target="B", type=RelationshipType.OTHER),
                Relationship(source="B", target="C", type=RelationshipType.OTHER),
            ]
        )
        _, rels = await kg.query_subgraph("A", depth=1)
        assert {(r.source, r.target) for r in rels} == {("A", "B")}
        entities, rels2 = await kg.query_subgraph("A", depth=2)
        assert {e.name for e in entities} == {"A", "B", "C"}
        assert len(rels2) == 2

    @pytest.mark.asyncio
    async def test_subgraph_unknown_entity(self) -> None:
        kg = _triangle()
        assert await kg.query_subgraph("nobody", depth=2) == ([], [])

    @pytest.mark.asyncio
    async def test_neighbors_deterministic_and_directional(self) -> None:
        kg = KnowledgeGraph()
        for name in ("Zed", "Amy", "Bob", "Carl"):
            await kg.add_entity(Entity(name=name, type=EntityType.PERSON))
        await kg.add_relationships(
            [
                Relationship(source="Bob", target="Zed", type=RelationshipType.OTHER),
                Relationship(source="Carl", target="Zed", type=RelationshipType.OTHER),
                Relationship(source="Zed", target="Amy", type=RelationshipType.OTHER),
            ]
        )
        outgoing = await kg.get_neighbors("zed", "outgoing")
        assert [e.name for e in outgoing] == ["Amy"]
        incoming = await kg.get_neighbors("zed", "incoming")
        assert [e.name for e in incoming] == ["Bob", "Carl"]
        both = await kg.get_neighbors("ZED", "both")
        # Deterministic (name-sorted) regardless of set iteration order.
        assert [e.name for e in both] == ["Amy", "Bob", "Carl"]

    @pytest.mark.asyncio
    async def test_neighbors_of_isolated_entity(self) -> None:
        kg = _triangle()
        assert await kg.get_neighbors("A", "incoming") == []


# ---------------------------------------------------------------------------
# Extractors — prompt shape, filtering, robustness
# ---------------------------------------------------------------------------


class TestEntityExtractor:
    """EntityExtractor prompt, parsing, and configured filters."""

    @pytest.mark.asyncio
    async def test_sends_extraction_prompt(self) -> None:
        client = _llm_client("[]")
        extractor = EntityExtractor(client)
        await extractor.extract("Some text about Alice.")

        messages = client.complete.call_args.args[0]
        assert messages[0].role == Role.SYSTEM
        assert "JSON array" in messages[0].content
        assert "entity" in messages[0].content.lower()
        assert messages[1].role == Role.USER
        assert messages[1].content == "Some text about Alice."

    @pytest.mark.asyncio
    async def test_parses_entities_with_normalization(self) -> None:
        payload = (
            '[{"name": "Alice", "type": "PERSON", '
            '"properties": {"age": 30}, "confidence": 0.9}]'
        )
        extractor = EntityExtractor(_llm_client(payload))
        entities = await extractor.extract("Alice is 30.")
        assert len(entities) == 1
        assert entities[0].name == "Alice"
        assert entities[0].type == EntityType.PERSON
        assert entities[0].properties == {"age": 30}
        assert entities[0].metadata["confidence"] == 0.9
        assert "extraction_time" in entities[0].metadata

    @pytest.mark.asyncio
    async def test_invalid_json_returns_empty_without_logging_payload(
        self, monkeypatch
    ) -> None:
        import quadkit.ai.rag.knowledge_graph.extractors as extractors_module

        sentinel = "SENTINEL-sensitive-llm-output"
        mock_logger = MagicMock()
        monkeypatch.setattr(extractors_module, "logger", mock_logger)
        extractor = EntityExtractor(_llm_client(sentinel))

        assert await extractor.extract("private input") == []
        assert sentinel not in str(mock_logger.mock_calls)
        mock_logger.error.assert_called_once_with(
            "entity_extraction_invalid_json", error_type="JSONDecodeError"
        )

    @pytest.mark.asyncio
    async def test_filters_to_allowed_types(self) -> None:
        payload = (
            '[{"name": "Alice", "type": "PERSON"}, '
            '{"name": "Tokyo", "type": "LOCATION"}]'
        )
        extractor = EntityExtractor(
            _llm_client(payload), entity_types=[EntityType.PERSON]
        )
        entities = await extractor.extract("Alice lives in Tokyo.")
        assert [e.name for e in entities] == ["Alice"]

    @pytest.mark.asyncio
    async def test_prompt_lists_configured_types(self) -> None:
        client = _llm_client("[]")
        extractor = EntityExtractor(
            client, entity_types=[EntityType.PERSON, EntityType.DATE]
        )
        await extractor.extract("x")
        system = client.complete.call_args.args[0][0].content
        assert "PERSON" in system
        assert "DATE" in system
        assert "ORGANIZATION" not in system

    @pytest.mark.asyncio
    async def test_unknown_type_is_skipped(self) -> None:
        payload = (
            '[{"name": "Alice", "type": "PERSON"}, {"name": "Glorb", "type": "ALIEN"}]'
        )
        extractor = EntityExtractor(_llm_client(payload))
        entities = await extractor.extract("text")
        assert [e.name for e in entities] == ["Alice"]

    @pytest.mark.asyncio
    async def test_min_confidence_filter(self) -> None:
        payload = (
            '[{"name": "Low", "type": "PERSON", "confidence": 0.3}, '
            '{"name": "High", "type": "PERSON", "confidence": 0.9}]'
        )
        extractor = EntityExtractor(_llm_client(payload), min_confidence=0.5)
        entities = await extractor.extract("text")
        assert [e.name for e in entities] == ["High"]

    @pytest.mark.asyncio
    async def test_malformed_items_are_skipped(self) -> None:
        payload = (
            '[42, {"no_name": true}, '
            '{"name": "OK", "type": "PERSON", "properties": "oops"}]'
        )
        extractor = EntityExtractor(_llm_client(payload))
        entities = await extractor.extract("text")
        assert [e.name for e in entities] == ["OK"]
        assert entities[0].properties == {}

    @pytest.mark.asyncio
    async def test_llm_error_raises_sanitized_rag_error(self, monkeypatch) -> None:
        import quadkit.ai.rag.knowledge_graph.extractors as extractors_module

        sentinel = "SENTINEL-sensitive-provider-error"
        mock_logger = MagicMock()
        monkeypatch.setattr(extractors_module, "logger", mock_logger)
        client = MagicMock()
        client.complete = AsyncMock(return_value=_err_result(RuntimeError(sentinel)))
        extractor = EntityExtractor(client)

        with pytest.raises(RAGError, match="Entity extraction failed") as exc_info:
            await extractor.extract("text")

        assert sentinel not in str(exc_info.value)
        mock_logger.error.assert_called_once_with(
            "entity_extraction_failed", error_type="RuntimeError"
        )
        assert sentinel not in str(mock_logger.error.call_args)


class TestRelationshipExtractor:
    """RelationshipExtractor prompt, parsing, and configured filters."""

    @pytest.mark.asyncio
    async def test_sends_extraction_prompt(self) -> None:
        client = _llm_client("[]")
        extractor = RelationshipExtractor(client)
        await extractor.extract("Some text.")

        messages = client.complete.call_args.args[0]
        assert messages[0].role == Role.SYSTEM
        assert "JSON array" in messages[0].content
        assert "relationship" in messages[0].content.lower()
        assert messages[1].role == Role.USER
        assert messages[1].content == "Some text."

    @pytest.mark.asyncio
    async def test_parses_and_filters_confidence(self) -> None:
        payload = (
            '[{"source": "A", "target": "B", "type": "WORKS_AT", '
            '"confidence": 0.9}, '
            '{"source": "C", "target": "D", "type": "WORKS_AT", '
            '"confidence": 0.2}]'
        )
        extractor = RelationshipExtractor(_llm_client(payload), min_confidence=0.5)
        rels = await extractor.extract("text")
        assert [(r.source, r.target) for r in rels] == [("A", "B")]
        assert rels[0].type == RelationshipType.WORKS_AT
        assert rels[0].confidence == 0.9

    @pytest.mark.asyncio
    async def test_filters_to_allowed_types(self) -> None:
        payload = (
            '[{"source": "A", "target": "B", "type": "WORKS_AT"}, '
            '{"source": "C", "target": "D", "type": "LOCATED_IN"}]'
        )
        extractor = RelationshipExtractor(
            _llm_client(payload), relationship_types=[RelationshipType.WORKS_AT]
        )
        rels = await extractor.extract("text")
        assert [(r.source, r.target) for r in rels] == [("A", "B")]

    @pytest.mark.asyncio
    async def test_prompt_lists_configured_types(self) -> None:
        client = _llm_client("[]")
        extractor = RelationshipExtractor(
            client, relationship_types=[RelationshipType.WORKS_AT]
        )
        await extractor.extract("x")
        system = client.complete.call_args.args[0][0].content
        assert "WORKS_AT" in system
        assert "LOCATED_IN" not in system

    @pytest.mark.asyncio
    async def test_unknown_type_is_skipped(self) -> None:
        payload = (
            '[{"source": "A", "target": "B", "type": "WORKS_AT"}, '
            '{"source": "C", "target": "D", "type": "BEFRIENDED"}]'
        )
        extractor = RelationshipExtractor(_llm_client(payload))
        rels = await extractor.extract("text")
        assert [(r.source, r.target) for r in rels] == [("A", "B")]

    @pytest.mark.asyncio
    async def test_malformed_items_are_skipped(self) -> None:
        payload = (
            '[42, {"source": "A", "target": 7}, '
            '{"source": "A", "target": "B", "type": "OTHER"}]'
        )
        extractor = RelationshipExtractor(_llm_client(payload))
        rels = await extractor.extract("text")
        assert [(r.source, r.target) for r in rels] == [("A", "B")]

    @pytest.mark.asyncio
    async def test_bad_confidence_coerced_to_default(self) -> None:
        payload = '[{"source": "A", "target": "B", "type": "OTHER", '
        payload += '"confidence": "high"}]'
        extractor = RelationshipExtractor(_llm_client(payload))
        rels = await extractor.extract("text")
        assert len(rels) == 1
        assert rels[0].confidence == 1.0

    @pytest.mark.asyncio
    async def test_invalid_json_returns_empty(self) -> None:
        extractor = RelationshipExtractor(_llm_client("nope"))
        assert await extractor.extract("text") == []

    @pytest.mark.asyncio
    async def test_llm_error_raises_rag_error(self) -> None:
        client = MagicMock()
        client.complete = AsyncMock(return_value=_err_result(RuntimeError("boom")))
        extractor = RelationshipExtractor(client)
        with pytest.raises(RAGError, match="Relationship extraction failed"):
            await extractor.extract("text")


# ---------------------------------------------------------------------------
# Builder and GraphRAG integration
# ---------------------------------------------------------------------------


class _DualFakeLLM:
    """Fake LLM that answers entity/relationship prompts separately."""

    def __init__(self, entities_json: str, relationships_json: str) -> None:
        self.entities_json = entities_json
        self.relationships_json = relationships_json
        self.calls: list[list[object]] = []

    async def complete(self, messages: list[object], **_: object) -> MagicMock:
        self.calls.append(messages)
        first = messages[0]
        system = getattr(first, "content", str(first))
        if "entity extraction" in system.lower():
            return _completion(self.entities_json)
        return _completion(self.relationships_json)


class TestKnowledgeGraphBuilder:
    """build_from_text / build_from_documents with a scripted LLM."""

    @pytest.mark.asyncio
    async def test_build_from_text(self) -> None:
        llm = _DualFakeLLM(
            entities_json='[{"name": "Alice", "type": "PERSON"}]',
            relationships_json='[{"source": "Alice", "target": "Acme", '
            '"type": "WORKS_AT"}]',
        )
        builder = KnowledgeGraphBuilder(llm)
        kg = await builder.build_from_text("Alice works at Acme.")

        names = {e.name for e in await kg.get_all_entities()}
        assert "Alice" in names
        rels = await kg.get_all_relationships()
        assert len(rels) == 1
        assert (rels[0].source, rels[0].target) == ("Alice", "Acme")

    @pytest.mark.asyncio
    async def test_build_from_documents_merged_and_unmerged(self) -> None:
        llm = _DualFakeLLM(
            entities_json='[{"name": "Solo", "type": "PERSON"}]',
            relationships_json="[]",
        )
        builder = KnowledgeGraphBuilder(llm)

        merged = await builder.build_from_documents(["doc one", "doc two"])
        assert isinstance(merged, KnowledgeGraph)
        assert len(merged) == 1

        unmerged = await builder.build_from_documents(
            ["doc one", "doc two"], merge=False
        )
        assert isinstance(unmerged, list)
        assert len(unmerged) == 2
        assert all(isinstance(g, KnowledgeGraph) for g in unmerged)


class TestGraphRAGIntegration:
    """Query expansion and graph-augmented retrieval."""

    @pytest.mark.asyncio
    async def test_expand_query_caps_and_includes_neighbors(self) -> None:
        kg = KnowledgeGraph()
        await kg.add_entities(
            [Entity(name=n, type=EntityType.PERSON) for n in ("Alice", "Bob")]
        )
        await kg.add_relationship(
            Relationship(source="Alice", target="Bob", type=RelationshipType.OTHER)
        )
        llm = _DualFakeLLM(
            entities_json='[{"name": "Alice", "type": "PERSON"}]',
            relationships_json="[]",
        )
        integration = GraphRAGIntegration(kg, MagicMock(), llm)

        queries = await integration.expand_query_with_graph(
            "who is alice", max_expansions=5
        )
        assert queries[0] == "who is alice"
        assert "who is alice Bob" in queries
        assert len(queries) <= 5

    @pytest.mark.asyncio
    async def test_retrieve_with_graph_dedupes_results(self) -> None:
        kg = KnowledgeGraph()
        await kg.add_entities(
            [Entity(name=n, type=EntityType.PERSON) for n in ("Alice", "Bob")]
        )
        await kg.add_relationship(
            Relationship(source="Alice", target="Bob", type=RelationshipType.OTHER)
        )
        doc_a = SimpleNamespace(id="doc-a", text="alpha")
        doc_b = SimpleNamespace(id="doc-b", text="beta")

        search_result = MagicMock()
        search_result.unwrap_or.return_value = [doc_a, doc_b]
        store = MagicMock()
        store.search = AsyncMock(return_value=search_result)

        # Entity extraction yields "Alice" (has neighbor "Bob") → the query
        # is expanded, so both searches return the same two documents.
        llm = _DualFakeLLM(
            entities_json='[{"name": "Alice", "type": "PERSON"}]',
            relationships_json="[]",
        )
        integration = GraphRAGIntegration(kg, store, llm)

        results = await integration.retrieve_with_graph("query", top_k=10)
        assert store.search.await_count == 2
        # Four raw results dedupe (by document id) to two unique documents.
        assert [d.id for d in results] == ["doc-a", "doc-b"]
