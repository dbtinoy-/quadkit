"""Document-centric adapters bridging embedding + vector storage."""

from __future__ import annotations

from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
from quadkit.vector.adapters.vector_store import VectorStoreAdapter

__all__ = [
    "DocumentVectorStoreAdapter",
    "VectorStoreAdapter",
]
