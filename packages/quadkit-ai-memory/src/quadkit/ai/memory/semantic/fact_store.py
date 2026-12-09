"""In-process fact store — stores subject/predicate/object triples."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


@dataclass
class StoredFact:
    """A single structured knowledge triple."""

    id: str
    owner_id: str
    subject: str
    predicate: str
    object_: str
    confidence: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)


class FactStore:
    """In-memory graph of subject/predicate/object facts.

    Used by SemanticMemoryStore to persist extracted knowledge.
    Facts are partitioned by owner_id to prevent cross-tenant access.
    """

    def __init__(self) -> None:
        """Initialise an empty fact store."""
        self._facts: dict[str, dict[str, StoredFact]] = {}

    def add(
        self,
        owner_id: str,
        subject: str,
        predicate: str,
        object_: str,
        confidence: float = 1.0,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Add a new fact triple.

        Args:
            owner_id: Owner/tenant scope for isolation.
            subject: Subject entity.
            predicate: Relationship type.
            object_: Object value.
            confidence: Confidence score in [0.0, 1.0].
            metadata: Optional additional metadata.

        Returns:
            Unique ID assigned to the stored fact.
        """
        fact_id = str(uuid4())
        self._facts.setdefault(owner_id, {})[fact_id] = StoredFact(
            id=fact_id,
            owner_id=owner_id,
            subject=subject,
            predicate=predicate,
            object_=object_,
            confidence=confidence,
            metadata=metadata or {},
        )
        logger.debug("fact_added")
        return fact_id

    def query_by_subject(self, owner_id: str, subject: str) -> list[dict[str, Any]]:
        """Return all facts where subject matches (case-insensitive prefix).

        Args:
            owner_id: Owner/tenant scope for isolation.
            subject: Subject to filter by.

        Returns:
            List of fact dicts (id, subject, predicate, object_, confidence).
        """
        lower = subject.lower()
        return [
            self._fact_to_dict(f)
            for f in self._facts.get(owner_id, {}).values()
            if f.subject.lower().startswith(lower)
        ]

    def get_entity_facts(self, owner_id: str, entity: str) -> list[dict[str, Any]]:
        """Return all facts mentioning *entity* as subject or object.

        Args:
            owner_id: Owner/tenant scope for isolation.
            entity: Entity name to search.

        Returns:
            List of matching fact dicts.
        """
        lower = entity.lower()
        return [
            self._fact_to_dict(f)
            for f in self._facts.get(owner_id, {}).values()
            if lower in f.subject.lower() or lower in f.object_.lower()
        ]

    def update_confidence(self, owner_id: str, fact_id: str, confidence: float) -> None:
        """Update the confidence of an existing fact.

        Args:
            owner_id: Owner/tenant scope for isolation.
            fact_id: ID of the fact to update.
            confidence: New confidence value in [0.0, 1.0].
        """
        owner_facts = self._facts.get(owner_id, {})
        if fact_id in owner_facts:
            fact = owner_facts[fact_id]
            owner_facts[fact_id] = StoredFact(
                id=fact.id,
                owner_id=fact.owner_id,
                subject=fact.subject,
                predicate=fact.predicate,
                object_=fact.object_,
                confidence=confidence,
                metadata=fact.metadata,
            )

    def delete(self, owner_id: str, fact_id: str) -> None:
        """Remove a fact.

        Args:
            owner_id: Owner/tenant scope for isolation.
            fact_id: ID of the fact to remove.
        """
        self._facts.get(owner_id, {}).pop(fact_id, None)

    def clear(self, owner_id: str | None = None) -> None:
        """Remove facts.

        Args:
            owner_id: If provided, clear only that owner's facts. If None,
                clear all facts (admin/test use only).
        """
        if owner_id is None:
            self._facts.clear()
        else:
            self._facts.pop(owner_id, None)

    @staticmethod
    def _fact_to_dict(f: StoredFact) -> dict[str, Any]:
        return {
            "id": f.id,
            "owner_id": f.owner_id,
            "subject": f.subject,
            "predicate": f.predicate,
            "object_": f.object_,
            "confidence": f.confidence,
            **f.metadata,
        }

    def __len__(self) -> int:
        return sum(len(v) for v in self._facts.values())


__all__ = ["FactStore", "StoredFact"]
