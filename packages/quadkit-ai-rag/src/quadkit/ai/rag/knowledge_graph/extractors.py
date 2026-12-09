from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from quadkit import serialization as json
from quadkit.ai.rag.exceptions import RAGError
from quadkit.ai.rag.knowledge_graph.types import (
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
)
from quadkit.contracts.ai.llm import ChatMessage, LLMClientProtocol, Role
from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


def _as_unit_interval(value: Any, default: float = 1.0) -> float:
    """Coerce LLM-provided confidence to a float, defaulting on bad input."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


class EntityExtractor:
    def __init__(
        self,
        llm_client: LLMClientProtocol,
        entity_types: list[EntityType | str] | None = None,
        min_confidence: float = 0.5,
    ) -> None:
        self.llm_client = llm_client
        self.entity_types = entity_types
        self.min_confidence = min_confidence
        self._allowed_types: set[EntityType] | None = (
            {EntityType(t) for t in entity_types} if entity_types else None
        )

    def _build_messages(self, text: str) -> list[ChatMessage]:
        if self.entity_types:
            allowed = ", ".join(str(t) for t in self.entity_types)
        else:
            allowed = ", ".join(str(t) for t in EntityType)
        system = (
            "You are an entity extraction system. Extract named entities "
            f"from the text. Allowed entity types: {allowed}. Respond with "
            "ONLY a JSON array (no prose, no markdown). Each element is an "
            'object with keys: "name" (string), "type" (one of the allowed '
            'types), "properties" (object, empty if none), and "confidence" '
            "(float between 0.0 and 1.0)."
        )
        return [
            ChatMessage(role=Role.SYSTEM, content=system),
            ChatMessage(role=Role.USER, content=text),
        ]

    async def extract(self, text: str) -> list[Entity]:
        # Call the LLM to extract entities as JSON and parse the result.
        try:
            result = await self.llm_client.complete(
                self._build_messages(text),
            )
            if result.is_err():
                raise result.unwrap_err()
            completion = result.unwrap()

            parsed = json.loads(completion.content)
            entities: list[Entity] = []
            for e in parsed:
                if not isinstance(e, dict):
                    continue
                name = e.get("name")
                if not isinstance(name, str):
                    continue

                raw_type = e.get("type", EntityType.OTHER)
                try:
                    etype = EntityType(raw_type)
                except ValueError:
                    logger.debug("entity_extraction_unknown_type")
                    continue
                if self._allowed_types is not None and etype not in self._allowed_types:
                    continue

                confidence = _as_unit_interval(e.get("confidence", 1.0))
                if confidence < self.min_confidence:
                    continue

                properties = e.get("properties", {})
                if not isinstance(properties, dict):
                    properties = {}

                ent = Entity(
                    name=name,
                    type=etype,
                    properties=properties,
                    metadata={
                        "extraction_time": datetime.now(UTC).isoformat(),
                        "confidence": confidence,
                    },
                )
                entities.append(ent)

            return entities
        except json.JSONDecodeError as exc:
            logger.error(
                "entity_extraction_invalid_json", error_type=type(exc).__name__
            )
            return []
        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            logger.error("entity_extraction_failed", error_type=type(exc).__name__)
            raise RAGError(f"Entity extraction failed ({type(exc).__name__})") from None


class RelationshipExtractor:
    def __init__(
        self,
        llm_client: LLMClientProtocol,
        relationship_types: list[RelationshipType | str] | None = None,
        min_confidence: float = 0.5,
    ) -> None:
        self.llm_client = llm_client
        self.relationship_types = relationship_types
        self.min_confidence = min_confidence
        self._allowed_types: set[RelationshipType] | None = (
            {RelationshipType(t) for t in relationship_types}
            if relationship_types
            else None
        )

    def _build_messages(self, text: str) -> list[ChatMessage]:
        if self.relationship_types:
            allowed = ", ".join(str(t) for t in self.relationship_types)
        else:
            allowed = ", ".join(str(t) for t in RelationshipType)
        system = (
            "You are a relationship extraction system. Extract relationships "
            f"between entities mentioned in the text. Allowed relationship "
            f"types: {allowed}. Respond with ONLY a JSON array (no prose, no "
            'markdown). Each element is an object with keys: "source" '
            '(string), "target" (string), "type" (one of the allowed '
            'types), and "confidence" (float between 0.0 and 1.0).'
        )
        return [
            ChatMessage(role=Role.SYSTEM, content=system),
            ChatMessage(role=Role.USER, content=text),
        ]

    async def extract(
        self,
        text: str,
        entities: list[Entity] | None = None,
    ) -> list[Relationship]:
        try:
            result = await self.llm_client.complete(
                self._build_messages(text),
            )
            if result.is_err():
                raise result.unwrap_err()
            completion = result.unwrap()

            rels_data = json.loads(completion.content)
            relationships: list[Relationship] = []
            for data in rels_data:
                if not isinstance(data, dict):
                    continue
                source = data.get("source")
                target = data.get("target")
                if not isinstance(source, str) or not isinstance(target, str):
                    continue

                raw_type = data.get("type", RelationshipType.OTHER)
                try:
                    rtype = RelationshipType(raw_type)
                except ValueError:
                    logger.debug("relationship_extraction_unknown_type")
                    continue
                if self._allowed_types is not None and rtype not in self._allowed_types:
                    continue

                confidence = _as_unit_interval(data.get("confidence", 1.0))
                if confidence < self.min_confidence:
                    continue

                rel = Relationship(
                    source=source,
                    target=target,
                    type=rtype,
                    confidence=confidence,
                    metadata={
                        "extraction_time": datetime.now(UTC).isoformat(),
                    },
                )
                relationships.append(rel)
            return relationships
        except json.JSONDecodeError as exc:
            logger.error(
                "relationship_extraction_invalid_json",
                error_type=type(exc).__name__,
            )
            return []
        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            logger.error(
                "relationship_extraction_failed", error_type=type(exc).__name__
            )
            raise RAGError(
                f"Relationship extraction failed ({type(exc).__name__})"
            ) from None
