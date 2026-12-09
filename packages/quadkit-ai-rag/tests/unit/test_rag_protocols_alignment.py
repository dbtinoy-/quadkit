"""Tests locking RAG protocol imports to the canonical contracts layer.

Enforces R5 of docs/quadkit-docs/guides/contracts.md: protocols shared
across packages have one canonical definition in quadkit-contracts; the
deleted local duplicate modules (quadkit.ai.rag.protocols and
quadkit.ai.rag.reranking.protocols) must not be resurrected, and the RAG
root resolves ChunkerProtocol to the contracts layer.
"""

from __future__ import annotations

import importlib
import importlib.util

from quadkit.contracts.ai.vector import ChunkerProtocol


class TestNoLocalProtocolDuplicates:
    """The local duplicate protocol modules are gone and stay gone."""

    def test_rag_protocols_module_deleted(self) -> None:
        """quadkit.ai.rag.protocols must not exist as a local duplicate."""
        assert importlib.util.find_spec("quadkit.ai.rag.protocols") is None

    def test_reranking_protocols_module_deleted(self) -> None:
        """quadkit.ai.rag.reranking.protocols must not exist as a duplicate."""
        assert importlib.util.find_spec("quadkit.ai.rag.reranking.protocols") is None

    def test_root_no_longer_exports_dead_protocols(self) -> None:
        """RAG root no longer exports the dead Reranker/ContextCompressor names."""
        rag = importlib.import_module("quadkit.ai.rag")
        assert not hasattr(rag, "RerankerProtocol")
        assert not hasattr(rag, "ContextCompressorProtocol")


class TestRootChunkerProtocolIsCanonical:
    """RAG root ChunkerProtocol resolves to the contracts definition."""

    def test_same_object_as_contracts(self) -> None:
        """quadkit.ai.rag.ChunkerProtocol is the contracts ChunkerProtocol."""
        rag = importlib.import_module("quadkit.ai.rag")
        assert rag.ChunkerProtocol is ChunkerProtocol

    def test_lazy_map_targets_contracts(self) -> None:
        """The lazy import map points ChunkerProtocol at quadkit.contracts."""
        rag = importlib.import_module("quadkit.ai.rag")
        assert rag._LAZY_IMPORTS["ChunkerProtocol"] == "quadkit.contracts.ai.vector"
