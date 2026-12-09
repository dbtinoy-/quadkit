"""Vector-backed memory backend — semantic search via DocumentVectorStoreProtocol."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, cast
from uuid import UUID, uuid4

from quadkit.ai.memory.exceptions import EmbeddingError, MemoryStoreError
from quadkit.contracts.ai.memory import (
    MemoryEntry,
    MemoryQuery,
    MemorySearchResult,
    MemoryStoreProtocol,
)
from quadkit.contracts.ai.vector import (
    Document,
    DocumentVectorStoreProtocol,
    SearchResultProtocol,
)
from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.contracts.data.vector.filters import Filter

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from quadkit.contracts.ai.vector import DocumentProtocol
    from quadkit.contracts.core.result import Result
    from quadkit.contracts.data.vector.exceptions import VectorError


class ScopedVectorMutations(Protocol):
    """Optional cooperative scope capability for ``VectorMemoryBackend``.

    Upsert must atomically insert or update only when the existing JSON scope
    matches, reporting the exact document ID on success. Delete must atomically
    match both scope fields and IDs and report an integer count. A zero delete
    count may mean absent or out of scope. Errors and cancellation can follow a
    committed operation; other unscoped APIs must be independently restricted.
    Structural conformance cannot verify these semantics.
    """

    async def upsert_scoped(
        self, document: DocumentProtocol, owner_id: str, namespace: str
    ) -> Result[str, VectorError]: ...

    async def delete_scoped(
        self, ids: list[str], owner_id: str, namespace: str
    ) -> Result[int, VectorError]: ...


class VersionedScopedVectorMutations(ScopedVectorMutations, Protocol):
    """Scoped capability that also compares per-write generation tags atomically.

    ``delete_scoped_versions`` deletes only IDs with both the given scope and
    exact JSON string ``_quadkit_memory_generation``. A zero count does not
    distinguish missing, mismatched, or deleted records. Writers must preserve
    the supplied tag on upsert. This is cooperative, not an authorization or
    complete-inventory mechanism.
    """

    async def delete_scoped_versions(
        self, versions: dict[str, str], owner_id: str, namespace: str
    ) -> Result[int, VectorError]: ...


class ConditionalVersionedScopedVectorMutations(
    VersionedScopedVectorMutations, Protocol
):
    """Optional atomic insert-if-absent and generation-conditional replace.

    False is a zero-row result, not an authorization decision. Providers must
    compare scope and exact generation in the same statement, and must not
    overwrite any occupied ID during insertion.
    """

    async def insert_scoped_generation(
        self, document: DocumentProtocol, owner_id: str, namespace: str
    ) -> Result[bool, VectorError]: ...

    async def replace_scoped_generation(
        self, document: DocumentProtocol, owner_id: str, namespace: str, expected: str
    ) -> Result[bool, VectorError]: ...


def _generation(value: object) -> str:
    if type(value) is not str:
        raise ValueError("Invalid vector memory generation")
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError("Invalid vector memory generation") from None
    if parsed.hex != value or parsed.version != 4:
        raise ValueError("Invalid vector memory generation")
    return value


def _identity(entry_id: object, owner_id: object, collection: object) -> None:
    if any(
        type(value) is not str or not value
        for value in (entry_id, owner_id, collection)
    ):
        raise ValueError("Invalid vector memory identity")


class VectorMemoryBackend:
    """MemoryStoreProtocol that persists entries as vector-searchable documents.

    The vector protocol exposes no metadata-only listing, so this backend
    keeps an in-process index of stored ids per owner for best-effort
    ``clear``. Entries persisted by an earlier process are not in that index.
    By default deletes and upserts operate by ID without an owner predicate.
    ``scoped_mutations=True`` requires a cooperative ``ScopedVectorMutations``
    implementation; it does not authorize callers or prevent bypass through
    other APIs. ``versioned_clear=True`` additionally requires cooperative
    versioned mutations and compares a per-write tag when clearing the vector
    index. Normal ``store`` and ``delete`` remain unversioned mutations. The
    explicit ``create_versioned``, ``replace_versioned`` and ``delete_versioned``
    APIs require no fallback; create/replace also need conditional-write support.
    The local index is incomplete and neither mode establishes tenant isolation.
    """

    def __init__(
        self,
        vector_store: DocumentVectorStoreProtocol,
        embed_fn: Callable[[str], Awaitable[list[float]]] | None = None,
        collection: str = "memory",
        fallback: MemoryStoreProtocol | None = None,
        *,
        scoped_mutations: bool = False,
        versioned_clear: bool = False,
    ) -> None:
        if versioned_clear and (
            not scoped_mutations
            or not callable(getattr(vector_store, "delete_scoped_versions", None))
        ):
            raise ValueError("Versioned clear requires scoped versioned mutations")
        if scoped_mutations and not all(
            callable(getattr(vector_store, name, None))
            for name in ("upsert_scoped", "delete_scoped")
        ):
            raise ValueError("Vector store does not support scoped mutations")
        self._scoped = cast(
            "ScopedVectorMutations | None", vector_store if scoped_mutations else None
        )
        self._versioned = cast(
            "VersionedScopedVectorMutations | None",
            vector_store if versioned_clear else None,
        )
        self._vs = vector_store
        self._embed_fn = embed_fn
        self._collection = collection
        self._fallback = fallback
        self._owner_ids: dict[str, set[str]] = {}
        self._owner_versions: dict[str, dict[str, int]] = {}
        self._owner_tokens: dict[str, dict[str, str]] = {}
        self._index_version = 0

    def _index(self, owner_id: str, entry_id: str, token: str | None = None) -> None:
        self._index_version += 1
        self._owner_ids.setdefault(owner_id, set()).add(entry_id)
        self._owner_versions.setdefault(owner_id, {})[entry_id] = self._index_version
        if token is not None:
            self._owner_tokens.setdefault(owner_id, {})[entry_id] = token

    def _forget_snapshot(self, owner_id: str, versions: dict[str, int]) -> None:
        current = self._owner_versions.get(owner_id, {})
        ids = self._owner_ids.get(owner_id, set())
        tokens = self._owner_tokens.get(owner_id, {})
        for entry_id, version in versions.items():
            if current.get(entry_id) == version:
                current.pop(entry_id, None)
                tokens.pop(entry_id, None)
                ids.discard(entry_id)
        if not ids:
            self._owner_ids.pop(owner_id, None)
            self._owner_versions.pop(owner_id, None)
            self._owner_tokens.pop(owner_id, None)

    async def _embed(self, text: str) -> list[float]:
        if self._embed_fn is None:
            raise EmbeddingError("No embed_fn provided — cannot produce embedding")
        return await self._embed_fn(text)

    def _to_document(self, entry: MemoryEntry) -> Document:
        metadata: dict[str, Any] = {
            "owner_id": entry.owner_id,
            "content": entry.content,
            "role": entry.role,
            "timestamp": entry.timestamp.isoformat(),
            "importance": entry.importance,
            "memory_metadata": entry.metadata,
            "collection": self._collection,
        }
        return Document(
            id=entry.id,
            text=entry.content,
            metadata=metadata,
            embedding=entry.embedding,
        )

    def _to_memory_result(
        self,
        hit: SearchResultProtocol,
        query: MemoryQuery,
    ) -> MemorySearchResult:
        metadata = hit.document.metadata
        timestamp_raw = metadata.get("timestamp", datetime.now(UTC).isoformat())
        try:
            timestamp = datetime.fromisoformat(str(timestamp_raw))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
        except ValueError:
            # A corrupted timestamp must not break the whole retrieval.
            timestamp = datetime.now(UTC)

        entry = MemoryEntry(
            id=hit.document.id or "",
            owner_id=str(metadata.get("owner_id", "")),
            content=metadata.get("content") or hit.document.text,
            role=str(metadata.get("role", "user")),
            timestamp=timestamp,
            importance=float(metadata.get("importance", 0.5)),
            metadata=cast("dict[str, Any]", metadata.get("memory_metadata", {})),
            embedding=cast(
                "list[float] | None", getattr(hit.document, "embedding", None)
            ),
        )
        combined_score = (
            query.relevance_weight * float(hit.score)
            + query.importance_weight * entry.importance
        )
        return MemorySearchResult(entry=entry, score=combined_score, source="vector")

    async def store(self, entry: MemoryEntry) -> None:
        token = uuid4().hex if self._versioned is not None else None
        await self._store(entry, token)

    def _require_explicit_versioned(self) -> VersionedScopedVectorMutations:
        if self._versioned is None or self._fallback is not None:
            raise ValueError(
                "Explicit versioned operations require versioned clear and no fallback"
            )
        return self._versioned

    async def create_versioned(self, entry: MemoryEntry, generation: str) -> bool:
        """Insert only when the ID is absent, using a fresh caller-held generation.

        False is a zero-row acknowledgement, not proof of why it matched no
        rows. An error or cancellation may follow commit; reconcile first.
        """
        return await self._conditional_write(entry, generation, None)

    async def replace_versioned(
        self, entry: MemoryEntry, expected_generation: str, generation: str
    ) -> bool:
        """Replace only a matching scope and expected generation.

        Use a globally fresh generation for each attempted write. False is a
        zero-row acknowledgement; an error or cancellation may follow commit.
        The caller must reconcile unknown outcomes before retrying.
        """
        expected = _generation(expected_generation)
        if expected == _generation(generation):
            raise ValueError("Replacement generation must be fresh")
        return await self._conditional_write(entry, generation, expected)

    async def _conditional_write(
        self, entry: MemoryEntry, generation: str, expected: str | None
    ) -> bool:
        versioned = self._require_explicit_versioned()
        _identity(entry.id, entry.owner_id, self._collection)
        token = _generation(generation)
        if not all(
            callable(getattr(versioned, method, None))
            for method in ("insert_scoped_generation", "replace_scoped_generation")
        ):
            raise ValueError(
                "Vector store does not support conditional versioned writes"
            )
        conditional = cast("ConditionalVersionedScopedVectorMutations", versioned)
        doc = await self._prepare_document(entry, token)
        try:
            if expected is None:
                result = await conditional.insert_scoped_generation(
                    doc, entry.owner_id, self._collection
                )
            else:
                result = await conditional.replace_scoped_generation(
                    doc, entry.owner_id, self._collection, expected
                )
            if result.is_err():
                raise MemoryStoreError(
                    "Vector versioned write failed; outcome unknown", store="vector"
                )
            changed = result.unwrap()
            if type(changed) is not bool:
                raise MemoryStoreError(
                    "Vector versioned write failed; outcome unknown", store="vector"
                )
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise MemoryStoreError(
                "Vector versioned write failed; outcome unknown", store="vector"
            ) from None
        if changed:
            self._index(entry.owner_id, entry.id, token)
        return changed

    async def _prepare_document(
        self, entry: MemoryEntry, token: str | None
    ) -> Document:
        vector = entry.embedding
        if vector is None:
            vector = await self._embed(entry.content)
        doc = self._to_document(
            MemoryEntry(
                id=entry.id,
                owner_id=entry.owner_id,
                content=entry.content,
                role=entry.role,
                timestamp=entry.timestamp,
                importance=entry.importance,
                metadata=entry.metadata,
                embedding=vector,
            )
        )
        if token is not None:
            doc.metadata["_quadkit_memory_generation"] = token
        return doc

    async def _store(self, entry: MemoryEntry, token: str | None) -> None:
        doc = await self._prepare_document(entry, token)
        try:
            if self._scoped is not None:
                scoped_result = await self._scoped.upsert_scoped(
                    doc, entry.owner_id, self._collection
                )
                if scoped_result.is_err() or scoped_result.unwrap() != entry.id:
                    raise MemoryStoreError("Vector add failed", store="vector")
            else:
                add_result = await self._vs.add([doc])
                if add_result.is_err():
                    raise MemoryStoreError("Vector add failed", store="vector")
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise MemoryStoreError("Vector add failed", store="vector") from None
        self._index(entry.owner_id, entry.id, token)
        if self._fallback is not None:
            await self._fallback.store(entry)

    async def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]:
        if {"owner_id", "collection"}.intersection(query.filters or {}):
            raise MemoryStoreError(
                "Vector query uses reserved scope filters", store="vector"
            )
        query_vector = await self._embed(query.query)
        raw_filters: dict[str, Any] = {
            "collection": self._collection,
            "owner_id": query.owner_id,
            **(query.filters or {}),
        }
        filter_conditions = [
            Filter.eq(key, value) for key, value in raw_filters.items()
        ]
        filters = (
            filter_conditions[0]
            if len(filter_conditions) == 1
            else Filter.and_(*filter_conditions)
        )
        search_result = await self._vs.search(
            query_vector,
            top_k=query.top_k,
            filters=filters,
        )
        if search_result.is_err():
            raise MemoryStoreError("Vector search failed", store="vector") from None

        hits = search_result.unwrap_or([])
        # Do not trust a backend to have enforced its filter. Missing metadata
        # also fails closed; silently dropping hits can mask a broken adapter.
        if any(
            hit.document.metadata.get("owner_id") != query.owner_id
            or hit.document.metadata.get("collection") != self._collection
            for hit in hits
        ):
            raise MemoryStoreError(
                "Vector search returned out-of-scope data", store="vector"
            )
        results = [self._to_memory_result(hit, query) for hit in hits]
        return [result for result in results if result.score >= query.min_relevance]

    async def get_recent(self, n: int, owner_id: str) -> list[MemoryEntry]:
        """Get the N most recent entries owned by ``owner_id``.

        The vector store cannot order by recency without a similarity
        query, so recency ordering is delegated to the fallback store.
        Without a fallback, returns an empty list.
        """
        if self._fallback is None:
            return []
        return await self._fallback.get_recent(n, owner_id)

    async def _delete_vectors(self, ids: list[str], owner_id: str) -> None:
        try:
            if self._scoped is None:
                result = await self._vs.delete(ids)
            else:
                result = await self._scoped.delete_scoped(
                    ids, owner_id, self._collection
                )
            if result.is_err():
                raise MemoryStoreError("Vector delete failed", store="vector")
            if self._scoped is not None:
                count = result.unwrap()
                if type(count) is not int or not 0 <= count <= len(set(ids)):
                    raise MemoryStoreError("Vector delete failed", store="vector")
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise MemoryStoreError("Vector delete failed", store="vector") from None

    async def delete(self, entry_id: str, owner_id: str) -> None:
        version = self._owner_versions.get(owner_id, {}).get(entry_id)
        await self._delete_vectors([entry_id], owner_id)
        if version is not None:
            self._forget_snapshot(owner_id, {entry_id: version})
        if self._fallback is not None:
            await self._fallback.delete(entry_id, owner_id)

    async def delete_versioned(
        self, entry_id: str, owner_id: str, generation: str
    ) -> bool:
        """Delete only the exact generation in this scope, without a fallback.

        False means no matching row, not why it did not match. An exception or
        cancellation may follow commit. The caller must supply the generation it
        intends to delete and reconcile unknown outcomes before retrying.
        """
        versioned = self._require_explicit_versioned()
        _identity(entry_id, owner_id, self._collection)
        generation = _generation(generation)
        version = self._owner_versions.get(owner_id, {}).get(entry_id)
        local_token = self._owner_tokens.get(owner_id, {}).get(entry_id)
        try:
            result = await versioned.delete_scoped_versions(
                {entry_id: generation}, owner_id, self._collection
            )
            if result.is_err():
                raise MemoryStoreError("Vector versioned delete failed", store="vector")
            count = result.unwrap()
            if type(count) is not int or count not in (0, 1):
                raise MemoryStoreError("Vector versioned delete failed", store="vector")
        except Exception:  # noqa: BLE001 -- redact provider exceptions
            raise MemoryStoreError(
                "Vector versioned delete failed", store="vector"
            ) from None
        if version is not None and local_token == generation:
            self._forget_snapshot(owner_id, {entry_id: version})
        return count == 1

    async def clear(self, owner_id: str) -> None:
        """Attempt to clear IDs indexed for ``owner_id`` in this process.

        A reported vector failure raises and retains the local index. When
        versioned clear is enabled, the vector statement compares the indexed
        per-write tags; direct delete and fallback clear are not version-fenced.
        A lost reply may follow a committed deletion. Reconcile outcomes and
        fence writers before retrying; success does not prove complete deletion.
        """
        versions = self._owner_versions.get(owner_id, {}).copy()
        if versions:
            try:
                if self._versioned is None:
                    await self._delete_vectors(sorted(versions), owner_id)
                else:
                    tokens = self._owner_tokens.get(owner_id, {})
                    if any(entry_id not in tokens for entry_id in versions):
                        raise MemoryStoreError("Vector clear failed", store="vector")
                    expected = {entry_id: tokens[entry_id] for entry_id in versions}
                    result = await self._versioned.delete_scoped_versions(
                        expected, owner_id, self._collection
                    )
                    if result.is_err():
                        raise MemoryStoreError("Vector clear failed", store="vector")
                    count = result.unwrap()
                    if type(count) is not int or not 0 <= count <= len(expected):
                        raise MemoryStoreError("Vector clear failed", store="vector")
            except Exception:  # noqa: BLE001 -- redact provider exceptions at boundary
                raise MemoryStoreError("Vector clear failed", store="vector") from None
            # Only forget generations that did not change in this process.
            self._forget_snapshot(owner_id, versions)
        if self._fallback is not None:
            await self._fallback.clear(owner_id)

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        store_result = await self._vs.health_check(timeout=timeout)
        status = (
            HealthStatus.HEALTHY if store_result.is_healthy() else HealthStatus.DEGRADED
        )
        return HealthCheckResult(
            component="memory.vector",
            status=status,
            message=(
                "Vector store healthy"
                if status == HealthStatus.HEALTHY
                else "Vector store degraded"
            ),
            details={"timeout": timeout},
        )


__all__ = [
    "ConditionalVersionedScopedVectorMutations",
    "ScopedVectorMutations",
    "VectorMemoryBackend",
    "VersionedScopedVectorMutations",
]
