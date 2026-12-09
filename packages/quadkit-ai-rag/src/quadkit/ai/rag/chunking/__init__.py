"""Document chunking strategies for RAG pipelines.

This module provides various chunking strategies to split documents into
smaller pieces suitable for embedding and retrieval.

Example:
    >>> from quadkit.ai.rag.chunking import FixedSizeChunker
    >>> chunker = FixedSizeChunker(chunk_size=500, overlap=50)
    >>> chunks = chunker.chunk("Long document text...")
"""

from __future__ import annotations

from quadkit.ai.rag.chunking.base import AbstractChunker
from quadkit.ai.rag.chunking.factory import create_chunker
from quadkit.ai.rag.chunking.strategies.custom import CustomChunker
from quadkit.ai.rag.chunking.strategies.fixed_size import FixedSizeChunker
from quadkit.ai.rag.chunking.strategies.recursive import RecursiveChunker
from quadkit.ai.rag.chunking.strategies.semantic import SemanticChunker
from quadkit.ai.rag.chunking.strategies.sliding_window import SlidingWindowChunker
from quadkit.ai.rag.chunking.strategies.token import TokenChunker
from quadkit.ai.rag.chunking.strategy_registry import ChunkingStrategyRegistry
from quadkit.ai.rag.chunking.types import Chunk, ChunkingConfig, ChunkingStrategy

__all__ = [
    "AbstractChunker",
    "Chunk",
    "ChunkingConfig",
    "ChunkingStrategy",
    "ChunkingStrategyRegistry",
    "CustomChunker",
    "FixedSizeChunker",
    "RecursiveChunker",
    "SemanticChunker",
    "SlidingWindowChunker",
    "TokenChunker",
    "create_chunker",
]
