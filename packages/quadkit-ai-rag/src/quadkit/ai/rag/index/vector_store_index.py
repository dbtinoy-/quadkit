"""VectorStoreIndex - Index implementation using vector store."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from quadkit.contracts.ai import ChunkerProtocol
from quadkit.contracts.ai.index import IndexProtocol, RAGIndexError
from quadkit.contracts.ai.llm import EmbeddingClientProtocol
from quadkit.contracts.ai.vector import (
    Document,
    DocumentProtocol,
    DocumentVectorStoreProtocol,
)
from quadkit.contracts.data.vector.filters import Filter, MetadataFilter
from quadkit.logging import (
    get_logger,
)
from quadkit.result import Err, Ok, Result

logger = get_logger(__name__)


class VectorStoreRetriever:
    """Retriever over a :class:`VectorStoreIndex`'s vector store.

    Embeds the query with the index's embedding client and delegates to
    the document vector store's similarity search. Returned by
    :meth:`VectorStoreIndex.as_retriever` for use with
    ``RetrieverQueryEngine`` (``await retriever.retrieve(query)``).

    Args:
        vector_store: The document vector store to search.
        embedding_client: The embedding client for query vectors.
        top_k: Default number of results.
        filters: Optional metadata filters applied to every search.
    """

    def __init__(
        self,
        vector_store: DocumentVectorStoreProtocol,
        embedding_client: EmbeddingClientProtocol,
        *,
        top_k: int = 10,
        filters: MetadataFilter | dict[str, Any] | None = None,
    ) -> None:
        self._vector_store = vector_store
        self._embedding_client = embedding_client
        self._top_k = top_k
        # Preserve the documented equality-dict convenience, but send the
        # canonical filter AST to document stores (never a backend-specific dict).
        if isinstance(filters, dict):
            conditions = [Filter.eq(key, value) for key, value in filters.items()]
            self._filters: MetadataFilter | None = (
                conditions[0]
                if len(conditions) == 1
                else Filter.and_(*conditions)
                if conditions
                else None
            )
        else:
            self._filters = filters

    async def retrieve(
        self, query: str, top_k: int | None = None
    ) -> Result[list[Any], RAGIndexError]:
        """Embed *query* and return the top matches as search results.

        Args:
            query: The query text.
            top_k: Override the default result count for this call.

        Returns:
            Ok(list of search results) on success, Err(RAGIndexError) on
            embedding or store failure.
        """
        try:
            embeddings = await self._embedding_client.embed([query])
        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(exc).__name__
            logger.error("index_retrieve_embed_failed", error_type=error_type)
            return Err(RAGIndexError(f"Failed to embed query ({error_type})"))

        result = await self._vector_store.search(
            embeddings[0],
            top_k=top_k or self._top_k,
            filters=self._filters,
        )
        if result.is_err():
            error = result.unwrap_err()
            return Err(
                RAGIndexError(f"Failed to search vector store ({type(error).__name__})")
            )
        return Ok(result.unwrap())


class VectorStoreIndex(IndexProtocol):
    """Index implementation using vector store with chunking and embeddings.

    Composes chunking, embeddings, and vector store to provide a complete
    indexing solution for RAG applications. Conforms to
    :class:`~quadkit.contracts.ai.index.IndexProtocol`: ``insert`` and
    ``delete`` return ``Result`` values and :meth:`as_retriever` produces a
    query retriever for ``RetrieverQueryEngine``.

    Example:
        >>> index = VectorStoreIndex(
        ...     vector_store=vector_store,
        ...     chunker=chunker,
        ...     embedding_client=embedding_client,
        ... )
        >>> doc = Document(text="Sample document text")
        >>> result = await index.insert([doc])
    """

    def __init__(
        self,
        vector_store: DocumentVectorStoreProtocol,
        chunker: ChunkerProtocol,
        embedding_client: EmbeddingClientProtocol,
    ) -> None:
        """Initialize VectorStoreIndex.

        Args:
            vector_store: The document vector store for storage and search.
            chunker: The chunker to split documents into smaller pieces.
            embedding_client: The embedding client for generating embeddings.
        """
        self._vector_store = vector_store
        self._chunker = chunker
        self._embedding_client = embedding_client

    async def insert(
        self, documents: list[Document]
    ) -> Result[list[str], RAGIndexError]:
        """Insert documents into the index.

        Chunks the documents, generates embeddings, and stores in the
        vector store.

        Args:
            documents: List of documents to insert.

        Returns:
            Ok(list of document IDs) on success.
            Err(RAGIndexError) on failure.
        """
        try:
            all_chunks: list[Document] = []
            for doc in documents:
                chunks = self._chunker.chunk(doc.text, doc.metadata)
                for chunk in chunks:
                    chunk_doc = Document(
                        text=chunk.text if hasattr(chunk, "text") else str(chunk),
                        metadata={**doc.metadata, **getattr(chunk, "metadata", {})},
                    )
                    all_chunks.append(chunk_doc)

            if not all_chunks:
                return Ok([])

            embeddings = await self._embedding_client.embed(
                [doc.text for doc in all_chunks]
            )

            # Document is a frozen dataclass — attach embeddings by
            # replacement, never via object.__setattr__
            embedded_chunks: list[DocumentProtocol] = [
                replace(doc, embedding=embedding)
                for doc, embedding in zip(all_chunks, embeddings, strict=True)
            ]

            result = await self._vector_store.add(embedded_chunks)
            if result.is_err():
                error = result.unwrap_err()
                return Err(
                    RAGIndexError(f"Failed to add documents ({type(error).__name__})")
                )

            return Ok(result.unwrap())

        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(exc).__name__
            logger.error("index_insert_failed", error_type=error_type)
            return Err(RAGIndexError(f"Failed to insert documents ({error_type})"))

    async def delete(self, ids: list[str]) -> Result[int, RAGIndexError]:
        """Delete documents by ID.

        Args:
            ids: List of document IDs to delete.

        Returns:
            Ok(count of deleted documents) on success.
            Err(RAGIndexError) on failure.
        """
        try:
            result = await self._vector_store.delete(ids)
            if result.is_err():
                error = result.unwrap_err()
                return Err(
                    RAGIndexError(
                        f"Failed to delete documents ({type(error).__name__})"
                    )
                )
            return Ok(result.unwrap())
        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(exc).__name__
            logger.error("index_delete_failed", error_type=error_type)
            return Err(RAGIndexError(f"Failed to delete documents ({error_type})"))

    def as_retriever(self, **kwargs: Any) -> VectorStoreRetriever:
        """Build a retriever over this index's vector store.

        Args:
            **kwargs: Retriever parameters — ``top_k`` (default 10) and
                ``filters`` (metadata dict) are supported.

        Returns:
            A :class:`VectorStoreRetriever` with ``retrieve(query)``.
        """
        return VectorStoreRetriever(
            self._vector_store,
            self._embedding_client,
            top_k=kwargs.get("top_k", 10),
            filters=kwargs.get("filters"),
        )


__all__ = ["VectorStoreIndex", "VectorStoreRetriever"]
