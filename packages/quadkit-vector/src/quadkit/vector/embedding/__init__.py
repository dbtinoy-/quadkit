"""OpenAI-compatible embedding client for quadkit-vector."""

from __future__ import annotations

from quadkit.vector.embedding.cache import EmbeddingCache, InMemoryEmbeddingCache
from quadkit.vector.embedding.client import OpenAICompatibleEmbeddingClient
from quadkit.vector.embedding.config import EmbeddingClientConfig

__all__ = [
    "EmbeddingCache",
    "EmbeddingClientConfig",
    "InMemoryEmbeddingCache",
    "OpenAICompatibleEmbeddingClient",
]
