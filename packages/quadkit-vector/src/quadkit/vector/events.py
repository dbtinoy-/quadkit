from __future__ import annotations

from dataclasses import dataclass

from quadkit.contracts.domain.events import DomainEvent


@dataclass(frozen=True, init=False)
class VectorIndexedEvent(DomainEvent):
    """Domain event for a document successfully indexed into a vector store.

    Downstream: observability, audit logging.
    """

    collection: str
    document_id: str


@dataclass(frozen=True, init=False)
class VectorSearchedEvent(DomainEvent):
    """Domain event for a similarity search performed against a vector collection.

    Downstream: analytics, quota tracking.
    """

    collection: str
    result_count: int


@dataclass(frozen=True, init=False)
class VectorDeletedEvent(DomainEvent):
    """Domain event for a document removed from a vector store.

    Downstream: audit logging, cache invalidation.
    """

    collection: str
    document_id: str
