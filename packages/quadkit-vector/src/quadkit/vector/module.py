"""Vector store module for dependency injection."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.contracts.ai.vector import DocumentVectorStoreProtocol
from quadkit.contracts.data.vector.protocols import (
    VectorCollectionProtocol,
    VectorStoreProtocol,
)
from quadkit.di.module import DynamicModule, Module, module

if TYPE_CHECKING:
    from quadkit.vector.config import VectorConfig


@module()
class VectorModule(Module):
    """Vector storage module — registers VectorStoreProtocol and VectorCollectionProtocol.

    Registers :class:`~quadkit.contracts.data.vector.protocols.VectorStoreProtocol`
    and :class:`~quadkit.contracts.data.vector.protocols.VectorCollectionProtocol`
    for constructor injection.

    Call :meth:`configure` to configure the vector backend (Qdrant, ChromaDB,
    PGVector, or in-memory), or :meth:`stub` for an isolated setup with
    no external service dependencies.

    Usage::

        from quadkit.vector.config import VectorConfig

        @module(
            imports=[VectorModule.configure(VectorConfig(backend="qdrant"))]
        )
        class AppModule(Module):
            pass
    """

    @classmethod
    def configure(
        cls,
        config: VectorConfig | Any | None = None,
        enable_reranking: bool = False,
    ) -> DynamicModule:
        """Create a VectorModule with explicit configuration.

        Args:
            config: :class:`~quadkit.vector.config.VectorConfig`, a plain
                ``dict`` of config values, or ``None`` to use environment
                variable defaults.
            enable_reranking: Enable cross-encoder reranking of retrieval
                results to improve relevance scoring.  Defaults to ``False``.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.

        Raises:
            TypeError: If *config* is not a ``VectorConfig``, ``dict``, or
                ``None``.
        """
        from quadkit.vector.config import VectorConfig
        from quadkit.vector.di.provider import VectorProvider

        if config is not None:
            if isinstance(config, dict):
                provider = VectorProvider(config=VectorConfig(**config))
            elif isinstance(config, VectorConfig):
                provider = VectorProvider(config=config)
            else:
                raise TypeError(
                    f"config must be VectorConfig or dict, got {type(config).__name__}"
                )
        else:
            provider = VectorProvider()

        return DynamicModule(
            module=cls,
            providers=[provider],
            exports=[
                VectorStoreProtocol,
                VectorCollectionProtocol,
                # The AI layer (RAG retrieval, agent retrieval tools, the
                # memory vector backend) resolves this protocol at boot.
                # Exporting only the infra pair left every one of those
                # consumers with None while the store itself was connected.
                DocumentVectorStoreProtocol,
            ],
        )

    @classmethod
    def stub(cls, config: VectorConfig | None = None) -> DynamicModule:
        """Create a VectorModule suitable for unit and integration testing.

        Uses an in-memory backend with no external service dependencies.

        Args:
            config: Optional :class:`~quadkit.vector.config.VectorConfig`
                override.  Uses safe in-memory defaults when ``None``.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        from quadkit.vector.di.provider import VectorProvider

        return DynamicModule(
            module=cls,
            providers=[VectorProvider(config=config)],
            exports=[
                VectorStoreProtocol,
                VectorCollectionProtocol,
                # The AI layer (RAG retrieval, agent retrieval tools, the
                # memory vector backend) resolves this protocol at boot.
                # Exporting only the infra pair left every one of those
                # consumers with None while the store itself was connected.
                DocumentVectorStoreProtocol,
            ],
        )


__all__ = ["VectorModule"]
