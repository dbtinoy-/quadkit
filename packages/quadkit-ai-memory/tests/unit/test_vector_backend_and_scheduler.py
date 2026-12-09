"""Unit tests for the vector memory backend and consolidation scheduler.

VectorMemoryBackend: store/retrieve/delete/clear scoping, the in-process
owner id index, timestamp hardening, and real store probing in
health_check. ConsolidationScheduler: aggregation, owner scoping, and
loop survival after a failed cycle.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from helpers import make_entry, make_query
import pytest

from quadkit.ai.memory.backends.vector import VectorMemoryBackend
from quadkit.ai.memory.config import ConsolidationConfig
from quadkit.ai.memory.consolidation.scheduler import ConsolidationScheduler
from quadkit.ai.memory.exceptions import EmbeddingError, MemoryStoreError
from quadkit.contracts.ai.memory import (
    ConsolidationResult,
    MemoryQuery,
)
from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.result import Err, Ok

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeVectorStore:
    """Structural DocumentVectorStoreProtocol fake recording calls."""

    def __init__(self, hits: list[Any] | None = None) -> None:
        self.added: list[list[Any]] = []
        self.deleted: list[list[str]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.hits = hits or []
        self.search_error: Exception | None = None
        self.health = HealthCheckResult(component="vector", status=HealthStatus.HEALTHY)

    async def add(self, documents: list[Any]) -> Ok[int, Any]:
        self.added.append(list(documents))
        return Ok(len(documents))

    async def search(
        self,
        vector: list[float],
        *,
        top_k: int = 10,
        filters: dict[str, Any] | None = None,
        score_threshold: float | None = None,
    ) -> Ok[list[Any], Any]:
        self.search_calls.append({"vector": vector, "top_k": top_k, "filters": filters})
        if self.search_error is not None:
            return Err(self.search_error)
        return Ok(list(self.hits))

    async def delete(self, ids: list[str]) -> Ok[int, Any]:
        self.deleted.append(list(ids))
        return Ok(len(ids))

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return self.health


def _hit(
    doc_id: str,
    text: str,
    score: float,
    metadata: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        document=SimpleNamespace(
            id=doc_id,
            text=text,
            metadata=metadata if metadata is not None else {},
            embedding=None,
        ),
        score=score,
    )


async def _embed(text: str) -> list[float]:
    return [0.1, 0.2, 0.3]


def _result(
    processed: int = 0,
    consolidated: int = 0,
    pruned: int = 0,
    extracted: int = 0,
    duration: float = 1.0,
) -> ConsolidationResult:
    return ConsolidationResult(
        entries_processed=processed,
        entries_consolidated=consolidated,
        entries_pruned=pruned,
        entities_extracted=extracted,
        duration_ms=duration,
    )


class _FakeConsolidator:
    def __init__(self, results: list[Any] | Exception | None = None) -> None:
        self.calls: list[list[Any]] = []
        if results is None:
            self._results: list[Any] = [_result()]
        elif isinstance(results, Exception):
            self._results = [results]
        else:
            self._results = list(results)

    async def consolidate(self, entries: list[Any]) -> ConsolidationResult:
        self.calls.append(list(entries))
        item = self._results.pop(0) if len(self._results) > 1 else self._results[0]
        if isinstance(item, Exception):
            raise item
        return item


class _FakeFallbackStore:
    def __init__(self) -> None:
        self.stored: list[Any] = []
        self.deleted: list[tuple[str, str]] = []
        self.cleared: list[str] = []
        self.recent: list[Any] = []

    async def store(self, entry: Any) -> None:
        self.stored.append(entry)

    async def retrieve(self, query: MemoryQuery) -> list[Any]:
        return []

    async def get_recent(self, n: int, owner_id: str) -> list[Any]:
        return list(self.recent[:n])

    async def delete(self, entry_id: str, owner_id: str) -> None:
        self.deleted.append((entry_id, owner_id))

    async def clear(self, owner_id: str) -> None:
        self.cleared.append(owner_id)

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return HealthCheckResult(component="fallback", status=HealthStatus.HEALTHY)


# ---------------------------------------------------------------------------
# VectorMemoryBackend — store
# ---------------------------------------------------------------------------


class TestVectorStore:
    @pytest.mark.asyncio
    async def test_store_adds_document_and_indexes(self) -> None:
        vs = _FakeVectorStore()
        backend = VectorMemoryBackend(vs)
        entry = make_entry(content="remember this", owner_id="alice", embedding=[0.5])

        await backend.store(entry)

        assert len(vs.added) == 1
        doc = vs.added[0][0]
        assert doc.id == entry.id
        assert doc.text == "remember this"
        assert doc.metadata["owner_id"] == "alice"
        assert doc.metadata["collection"] == "memory"
        assert backend._owner_ids["alice"] == {entry.id}

    @pytest.mark.asyncio
    async def test_store_embeds_when_no_embedding(self) -> None:
        vs = _FakeVectorStore()
        backend = VectorMemoryBackend(vs, embed_fn=_embed)
        entry = make_entry()

        await backend.store(entry)

        assert vs.added[0][0].embedding == [0.1, 0.2, 0.3]

    @pytest.mark.asyncio
    async def test_store_without_embed_fn_raises(self) -> None:
        backend = VectorMemoryBackend(_FakeVectorStore())
        entry = make_entry()
        with pytest.raises(EmbeddingError):
            await backend.store(entry)

    @pytest.mark.asyncio
    async def test_store_add_failure_raises_and_does_not_index(self) -> None:
        vs = _FakeVectorStore()
        vs.add = AsyncMock(return_value=Err(RuntimeError("boom")))
        backend = VectorMemoryBackend(vs)
        entry = make_entry(owner_id="alice", embedding=[0.5])

        with pytest.raises(MemoryStoreError, match="Vector add failed"):
            await backend.store(entry)
        assert backend._owner_ids.get("alice", set()) == set()

    @pytest.mark.asyncio
    async def test_store_delegates_to_fallback(self) -> None:
        fallback = _FakeFallbackStore()
        backend = VectorMemoryBackend(_FakeVectorStore(), fallback=fallback)
        entry = make_entry(embedding=[0.5])

        await backend.store(entry)
        assert fallback.stored == [entry]


# ---------------------------------------------------------------------------
# VectorMemoryBackend — retrieve
# ---------------------------------------------------------------------------


class TestVectorRetrieve:
    @pytest.mark.asyncio
    async def test_retrieve_scores_and_min_relevance(self) -> None:
        vs = _FakeVectorStore(
            hits=[
                _hit(
                    "e1",
                    "text one",
                    0.9,
                    {
                        "owner_id": "alice",
                        "collection": "memory",
                        "content": "c1",
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "importance": 0.8,
                        "memory_metadata": {"k": "v"},
                    },
                ),
                _hit(
                    "e2",
                    "text two",
                    0.1,
                    {
                        "owner_id": "alice",
                        "collection": "memory",
                        "content": "c2",
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "importance": 0.1,
                        "memory_metadata": {},
                    },
                ),
            ]
        )
        backend = VectorMemoryBackend(vs, embed_fn=_embed)
        query = make_query(top_k=5, min_relevance=0.5, owner_id="alice")

        results = await backend.retrieve(query)

        # call shape
        call = vs.search_calls[0]
        assert call["vector"] == [0.1, 0.2, 0.3]
        assert call["top_k"] == 5
        filters = call["filters"]
        conditions = getattr(filters, "conditions", [filters])
        by_field = {c.field: c.value for c in conditions}
        assert by_field["collection"] == "memory"
        assert by_field["owner_id"] == "alice"

        # e1: 0.4*0.9 + 0.3*0.8 = 0.60 ; e2: 0.4*0.1 + 0.3*0.1 = 0.07
        assert len(results) == 1
        assert results[0].entry.id == "e1"
        assert results[0].entry.metadata == {"k": "v"}
        assert results[0].score == pytest.approx(0.6)
        assert results[0].source == "vector"

    @pytest.mark.asyncio
    async def test_retrieve_search_failure_raises(self) -> None:
        vs = _FakeVectorStore()
        vs.search_error = RuntimeError("index down")
        backend = VectorMemoryBackend(vs, embed_fn=_embed)

        with pytest.raises(MemoryStoreError, match="Vector search failed"):
            await backend.retrieve(make_query())

    @pytest.mark.asyncio
    async def test_retrieve_corrupt_timestamp_falls_back(self) -> None:
        vs = _FakeVectorStore(
            hits=[
                _hit(
                    "e1",
                    "t",
                    0.9,
                    {
                        "owner_id": "owner-1",
                        "collection": "memory",
                        "content": "c",
                        "timestamp": "not-a-date",
                        "importance": 0.5,
                        "memory_metadata": {},
                    },
                )
            ]
        )
        backend = VectorMemoryBackend(vs, embed_fn=_embed)

        results = await backend.retrieve(make_query())

        assert len(results) == 1
        assert results[0].entry.timestamp.tzinfo is not None

    @pytest.mark.asyncio
    async def test_retrieve_content_falls_back_to_document_text(self) -> None:
        vs = _FakeVectorStore(
            hits=[
                _hit(
                    "e1",
                    "doc text",
                    0.9,
                    {
                        "owner_id": "owner-1",
                        "collection": "memory",
                        "content": None,
                        "importance": 0.5,
                        "memory_metadata": {},
                    },
                )
            ]
        )
        backend = VectorMemoryBackend(vs, embed_fn=_embed)

        results = await backend.retrieve(make_query())
        assert results[0].entry.content == "doc text"

    @pytest.mark.asyncio
    async def test_get_recent_delegation(self) -> None:
        fallback = _FakeFallbackStore()
        backend = VectorMemoryBackend(_FakeVectorStore(), fallback=fallback)
        entries = [make_entry()]
        fallback.recent = entries

        assert await backend.get_recent(5, "alice") == entries

        no_fallback = VectorMemoryBackend(_FakeVectorStore())
        assert await no_fallback.get_recent(5, "alice") == []


# ---------------------------------------------------------------------------
# VectorMemoryBackend — delete / clear / health
# ---------------------------------------------------------------------------


class TestVectorDeleteClearHealth:
    @pytest.mark.asyncio
    async def test_delete_removes_from_index_and_delegates(self) -> None:
        vs = _FakeVectorStore()
        fallback = _FakeFallbackStore()
        backend = VectorMemoryBackend(vs, fallback=fallback)
        entry = make_entry(owner_id="alice", embedding=[0.5])

        await backend.store(entry)
        await backend.delete(entry.id, "alice")

        assert vs.deleted == [[entry.id]]
        assert backend._owner_ids.get("alice", set()) == set()
        assert fallback.deleted == [(entry.id, "alice")]

    @pytest.mark.asyncio
    async def test_clear_deletes_only_that_owner(self) -> None:
        """clear(owner) must remove that owner's vector docs, not just
        delegate to the fallback — the vector layer was previously
        never cleared."""
        vs = _FakeVectorStore()
        fallback = _FakeFallbackStore()
        backend = VectorMemoryBackend(vs, fallback=fallback)
        a1 = make_entry(owner_id="alice", embedding=[0.5])
        a2 = make_entry(owner_id="alice", embedding=[0.5])
        b1 = make_entry(owner_id="bob", embedding=[0.5])
        for e in (a1, a2, b1):
            await backend.store(e)

        await backend.clear("alice")

        assert vs.deleted == [sorted([a1.id, a2.id])]
        assert backend._owner_ids["bob"] == {b1.id}
        assert "alice" not in backend._owner_ids
        assert fallback.cleared == ["alice"]

    @pytest.mark.asyncio
    async def test_clear_unknown_owner_skips_vector_delete(self) -> None:
        vs = _FakeVectorStore()
        fallback = _FakeFallbackStore()
        backend = VectorMemoryBackend(vs, fallback=fallback)

        await backend.clear("nobody")

        assert vs.deleted == []
        assert fallback.cleared == ["nobody"]

    @pytest.mark.asyncio
    async def test_health_check_probes_store(self) -> None:
        healthy = _FakeVectorStore()
        backend = VectorMemoryBackend(healthy)
        result = await backend.health_check()
        assert result.status == HealthStatus.HEALTHY
        assert result.component == "memory.vector"

        degraded = _FakeVectorStore()
        degraded.health = HealthCheckResult(
            component="vector",
            status=HealthStatus.DEGRADED,
            message="slow",
        )
        backend2 = VectorMemoryBackend(degraded)
        result2 = await backend2.health_check()
        assert result2.status == HealthStatus.DEGRADED
        assert result2.message == "Vector store degraded"
        assert "slow" not in (result2.message or "")


# ---------------------------------------------------------------------------
# ConsolidationScheduler
# ---------------------------------------------------------------------------


class TestSchedulerRunOnce:
    @pytest.mark.asyncio
    async def test_run_once_aggregates_owners(self) -> None:
        store = _FakeFallbackStore()
        consolidator = _FakeConsolidator(
            [_result(processed=2, pruned=1), _result(processed=3, pruned=1)]
        )
        scheduler = ConsolidationScheduler(store, consolidator, owners=["alice", "bob"])

        result = await scheduler.run_once()

        assert len(consolidator.calls) == 2
        assert result.entries_processed == 5
        assert result.entries_pruned == 2
        assert result.duration_ms == pytest.approx(2.0)

    @pytest.mark.asyncio
    async def test_run_once_no_owners_zeroed(self) -> None:
        store = _FakeFallbackStore()
        store.recent = [make_entry()]
        consolidator = _FakeConsolidator()
        scheduler = ConsolidationScheduler(
            store, consolidator, config=ConsolidationConfig(), owners=None
        )

        result = await scheduler.run_once()

        assert result.entries_processed == 0
        assert consolidator.calls == []  # store never touched

    @pytest.mark.asyncio
    async def test_run_once_fetches_batch_buffer(self) -> None:
        class _CountingStore:
            def __init__(self) -> None:
                self.n: list[int] = []

            async def get_recent(self, n: int, owner_id: str) -> list[Any]:
                self.n.append(n)
                return []

        store = _CountingStore()
        scheduler = ConsolidationScheduler(
            store,
            _FakeConsolidator(),
            config=ConsolidationConfig(batch_size=7),
            owners=["alice"],
        )

        await scheduler.run_once()
        assert store.n == [70]  # batch_size * 10


class TestSchedulerLifecycle:
    @pytest.mark.asyncio
    async def test_start_disabled_creates_no_task(self) -> None:
        scheduler = ConsolidationScheduler(
            _FakeFallbackStore(),
            _FakeConsolidator(),
            config=ConsolidationConfig(enabled=False),
            owners=["alice"],
        )

        await scheduler.start()
        assert scheduler._task is None
        await scheduler.stop()  # no-op

    @pytest.mark.asyncio
    async def test_loop_survives_cycle_error_without_logging_error_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failing cycle stays recoverable and logs only the exception type."""
        import quadkit.ai.memory.consolidation.scheduler as scheduler_module

        sentinel = "SENSITIVE_CONSOLIDATION_ERROR_SENTINEL"
        mock_logger = MagicMock()
        monkeypatch.setattr(scheduler_module, "logger", mock_logger)
        consolidator = _FakeConsolidator([ValueError(sentinel), _result(processed=1)])
        scheduler = ConsolidationScheduler(
            _FakeFallbackStore(),
            consolidator,
            config=ConsolidationConfig(enabled=True, interval_seconds=0.01),
            owners=["alice"],
        )

        await scheduler.start()
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while len(consolidator.calls) < 2:
                if asyncio.get_running_loop().time() > deadline:
                    pytest.fail("loop did not run a second cycle")
                await asyncio.sleep(0.005)
            assert scheduler._task is not None
            assert not scheduler._task.done()
        finally:
            await scheduler.stop()

        assert len(consolidator.calls) == 2
        assert scheduler._task is None
        mock_logger.error.assert_called_once_with(
            "consolidation_cycle_failed", error_type="ValueError"
        )
        assert sentinel not in str(mock_logger.mock_calls)

    @pytest.mark.asyncio
    async def test_stop_cancels_running_loop(self) -> None:
        scheduler = ConsolidationScheduler(
            _FakeFallbackStore(),
            _FakeConsolidator(),
            config=ConsolidationConfig(enabled=True, interval_seconds=0.5),
            owners=["alice"],
        )

        await scheduler.start()
        assert scheduler._task is not None
        await scheduler.stop()
        assert scheduler._task is None

    @pytest.mark.asyncio
    async def test_double_start_keeps_single_task(self) -> None:
        """A second start is a no-op: no orphaned task, no doubled work."""
        scheduler = ConsolidationScheduler(
            _FakeFallbackStore(),
            _FakeConsolidator(),
            config=ConsolidationConfig(enabled=True, interval_seconds=3600),
            owners=["alice"],
        )

        await scheduler.start()
        first = scheduler._task
        await scheduler.start()
        assert scheduler._task is first
        assert len(scheduler._background_tasks) == 1
        await scheduler.stop()
        assert scheduler._task is None
        assert first is not None and first.done()

    @pytest.mark.asyncio
    async def test_stop_before_start_is_noop(self) -> None:
        """Stopping a never-started scheduler does not raise."""
        scheduler = ConsolidationScheduler(
            _FakeFallbackStore(),
            _FakeConsolidator(),
            config=ConsolidationConfig(enabled=True, interval_seconds=3600),
            owners=["alice"],
        )
        await scheduler.stop()
        assert scheduler._task is None


class TestVectorTenantBoundaries:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("reserved", ["owner_id", "collection"])
    async def test_reserved_filters_cannot_override_scope(self, reserved: str) -> None:
        vs = _FakeVectorStore()
        embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        backend = VectorMemoryBackend(vs, embed_fn=embed)
        query = MemoryQuery(owner_id="alice", query="x", filters={reserved: "bob"})
        with pytest.raises(MemoryStoreError, match="reserved"):
            await backend.retrieve(query)
        assert not vs.search_calls
        embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_nonreserved_filter_preserves_scope(self) -> None:
        vs = _FakeVectorStore()
        backend = VectorMemoryBackend(vs, embed_fn=_embed)
        await backend.retrieve(
            MemoryQuery(owner_id="alice", query="x", filters={"role": "user"})
        )
        conditions = vs.search_calls[0]["filters"].conditions
        assert {c.field: c.value for c in conditions} == {
            "owner_id": "alice",
            "collection": "memory",
            "role": "user",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "metadata",
        [
            {"owner_id": "bob", "collection": "memory"},
            {"owner_id": "alice", "collection": "other"},
            {"collection": "memory"},
            {"owner_id": "alice"},
            {},
        ],
    )
    async def test_untrusted_search_results_must_match_owner_and_collection(
        self, metadata: dict[str, Any]
    ) -> None:
        vs = _FakeVectorStore(
            hits=[
                _hit("good", "ok", 0.9, {"owner_id": "alice", "collection": "memory"}),
                _hit("bad", "secret", 0.9, metadata),
            ]
        )
        backend = VectorMemoryBackend(vs, embed_fn=_embed)
        with pytest.raises(MemoryStoreError, match="out-of-scope"):
            await backend.retrieve(make_query(owner_id="alice"))


@pytest.mark.asyncio
async def test_vector_clear_failure_retains_index_and_skips_fallback():
    vs = _FakeVectorStore()
    fallback = _FakeFallbackStore()
    backend = VectorMemoryBackend(vs, fallback=fallback)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    await backend.store(entry)
    vs.delete = AsyncMock(side_effect=[Err(RuntimeError("private detail")), Ok(1)])
    with pytest.raises(MemoryStoreError, match="Vector clear failed") as exc:
        await backend.clear("alice")
    assert "private detail" not in str(exc.value)
    assert backend._owner_ids["alice"] == {entry.id}
    assert fallback.cleared == []
    await backend.clear("alice")
    assert vs.delete.await_count == 2
    assert backend._owner_ids.get("alice", set()) == set()
    assert fallback.cleared == ["alice"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RuntimeError("provider detail"), asyncio.CancelledError()]
)
async def test_vector_clear_exception_or_cancellation_keeps_index(error):
    vs = _FakeVectorStore()
    fallback = _FakeFallbackStore()
    backend = VectorMemoryBackend(vs, fallback=fallback)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    await backend.store(entry)
    vs.delete = AsyncMock(side_effect=error)
    expected = (
        asyncio.CancelledError
        if isinstance(error, asyncio.CancelledError)
        else MemoryStoreError
    )
    with pytest.raises(expected):
        await backend.clear("alice")
    assert backend._owner_ids["alice"] == {entry.id}
    assert fallback.cleared == []


@pytest.mark.asyncio
@pytest.mark.parametrize("same_id", [False, True])
@pytest.mark.parametrize("operation", ["clear", "delete"])
async def test_vector_inflight_delete_preserves_new_successful_index(
    operation, same_id
):
    vs = _FakeVectorStore()
    backend = VectorMemoryBackend(vs)
    old = make_entry(owner_id="alice", embedding=[0.5])
    await backend.store(old)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed_delete(ids):
        entered.set()
        await finish.wait()
        return Ok(len(ids))

    vs.delete = delayed_delete
    task = asyncio.create_task(
        backend.clear("alice")
        if operation == "clear"
        else backend.delete(old.id, "alice")
    )
    await entered.wait()
    new = old if same_id else make_entry(owner_id="alice", embedding=[0.5])
    try:
        await backend.store(new)
    finally:
        finish.set()
        await task
    assert new.id in backend._owner_ids["alice"]


@pytest.mark.asyncio
async def test_vector_clear_fallback_failure_is_partial_and_retryable():
    vs = _FakeVectorStore()
    fallback = _FakeFallbackStore()
    fallback.clear = AsyncMock(side_effect=[RuntimeError("fallback failed"), None])
    backend = VectorMemoryBackend(vs, fallback=fallback)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    await backend.store(entry)
    with pytest.raises(RuntimeError, match="fallback failed"):
        await backend.clear("alice")
    assert vs.deleted == [[entry.id]]
    assert "alice" not in backend._owner_ids
    await backend.clear("alice")
    assert vs.deleted == [[entry.id]]
    assert fallback.clear.await_count == 2


def test_scoped_mutations_require_explicit_capability():
    with pytest.raises(ValueError, match="scoped mutations"):
        VectorMemoryBackend(_FakeVectorStore(), scoped_mutations=True)


@pytest.mark.asyncio
async def test_scoped_operations_never_call_unscoped_or_fallback_after_failure():
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock(return_value=Ok("wrong-id"))
    vs.delete_scoped = AsyncMock(return_value=Ok(True))
    fallback = _FakeFallbackStore()
    backend = VectorMemoryBackend(vs, fallback=fallback, scoped_mutations=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    with pytest.raises(MemoryStoreError, match="Vector add failed"):
        await backend.store(entry)
    assert not fallback.stored
    assert not vs.added
    vs.upsert_scoped.return_value = Ok(entry.id)
    await backend.store(entry)
    doc, owner, namespace = vs.upsert_scoped.await_args.args
    assert (doc.id, owner, namespace) == (entry.id, "alice", "memory")
    with pytest.raises(MemoryStoreError, match="Vector delete failed"):
        await backend.delete(entry.id, "alice")
    assert not fallback.deleted
    assert not vs.deleted
    assert backend._owner_ids["alice"] == {entry.id}
    vs.delete_scoped.return_value = Err(RuntimeError("secret"))
    with pytest.raises(MemoryStoreError, match="Vector clear failed") as exc:
        await backend.clear("alice")
    assert "secret" not in str(exc.value)
    assert not fallback.cleared
    assert backend._owner_ids["alice"] == {entry.id}
    vs.delete_scoped.return_value = Ok(0)
    await backend.clear("alice")
    assert fallback.cleared == ["alice"]
    assert vs.delete_scoped.await_args.args == ([entry.id], "alice", "memory")


@pytest.mark.asyncio
async def test_scoped_failure_is_redacted_and_cancellation_propagates():
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock(side_effect=RuntimeError("credential"))
    vs.delete_scoped = AsyncMock(side_effect=asyncio.CancelledError())
    backend = VectorMemoryBackend(vs, scoped_mutations=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    with pytest.raises(MemoryStoreError) as exc:
        await backend.store(entry)
    assert "credential" not in str(exc.value)
    with pytest.raises(asyncio.CancelledError):
        await backend.delete(entry.id, "alice")


def test_versioned_clear_requires_scoped_capability():
    vs = _FakeVectorStore()
    with pytest.raises(ValueError, match="Versioned clear"):
        VectorMemoryBackend(vs, versioned_clear=True)
    vs.upsert_scoped = AsyncMock()
    vs.delete_scoped = AsyncMock()
    with pytest.raises(ValueError, match="Versioned clear"):
        VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)


@pytest.mark.asyncio
async def test_versioned_clear_uses_stored_token_and_retains_hint_on_failure():
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock(return_value=Err(RuntimeError("secret")))
    fallback = _FakeFallbackStore()
    backend = VectorMemoryBackend(
        vs, scoped_mutations=True, versioned_clear=True, fallback=fallback
    )
    entry = make_entry(owner_id="alice", embedding=[0.5])
    vs.upsert_scoped.return_value = Ok(entry.id)
    await backend.store(entry)
    document = vs.upsert_scoped.await_args.args[0]
    token = document.metadata["_quadkit_memory_generation"]
    assert len(token) == 32
    with pytest.raises(MemoryStoreError, match="Vector clear failed") as exc:
        await backend.clear("alice")
    assert "secret" not in str(exc.value)
    assert not fallback.cleared
    assert backend._owner_ids["alice"] == {entry.id}
    vs.delete_scoped.assert_not_awaited()
    assert vs.delete_scoped_versions.await_args.args == (
        {entry.id: token},
        "alice",
        "memory",
    )
    vs.delete_scoped_versions.return_value = Ok(True)
    with pytest.raises(MemoryStoreError, match="Vector clear failed"):
        await backend.clear("alice")
    assert backend._owner_tokens["alice"][entry.id] == token
    vs.delete_scoped_versions.return_value = Ok(0)
    await backend.clear("alice")
    assert "alice" not in backend._owner_ids
    assert "alice" not in backend._owner_tokens
    assert fallback.cleared == ["alice"]


@pytest.mark.asyncio
async def test_versioned_clear_missing_token_fails_without_delete_or_fallback():
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock()
    fallback = _FakeFallbackStore()
    backend = VectorMemoryBackend(
        vs, scoped_mutations=True, versioned_clear=True, fallback=fallback
    )
    entry = make_entry(owner_id="alice", embedding=[0.5])
    vs.upsert_scoped.return_value = Ok(entry.id)
    await backend.store(entry)
    backend._owner_tokens["alice"].clear()
    with pytest.raises(MemoryStoreError, match="Vector clear failed"):
        await backend.clear("alice")
    assert backend._owner_ids["alice"] == {entry.id}
    vs.delete_scoped_versions.assert_not_awaited()
    assert not fallback.cleared


@pytest.mark.asyncio
async def test_versioned_clear_keeps_new_local_token_when_write_completes_during_clear():
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.delete_scoped = AsyncMock()
    started, finish = asyncio.Event(), asyncio.Event()
    captured = []

    async def delayed_delete(versions, owner, namespace):
        captured.append(dict(versions))
        started.set()
        await finish.wait()
        return Ok(0)

    vs.delete_scoped_versions = AsyncMock(side_effect=delayed_delete)
    backend = VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    vs.upsert_scoped.return_value = Ok(entry.id)
    await backend.store(entry)
    old_token = backend._owner_tokens["alice"][entry.id]
    task = asyncio.create_task(backend.clear("alice"))
    await asyncio.wait_for(started.wait(), 5)
    try:
        await backend.store(entry)
        new_token = backend._owner_tokens["alice"][entry.id]
        assert new_token != old_token
    finally:
        finish.set()
        await asyncio.wait_for(task, 5)
    assert captured == [{entry.id: old_token}]
    assert backend._owner_tokens["alice"][entry.id] == new_token
    assert backend._owner_ids["alice"] == {entry.id}


@pytest.mark.asyncio
async def test_versioned_clear_cancellation_retains_index():
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock(side_effect=asyncio.CancelledError())
    backend = VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    vs.upsert_scoped.return_value = Ok(entry.id)
    await backend.store(entry)
    token = backend._owner_tokens["alice"][entry.id]
    with pytest.raises(asyncio.CancelledError):
        await backend.clear("alice")
    assert backend._owner_tokens["alice"][entry.id] == token
    assert backend._owner_ids["alice"] == {entry.id}


@pytest.mark.asyncio
async def test_explicit_generation_store_delete_are_scoped_and_validated():
    from uuid import uuid4

    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.insert_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.replace_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock(return_value=Ok(1))
    backend = VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    vs.upsert_scoped.return_value = Ok(entry.id)
    generation = uuid4().hex
    await backend.create_versioned(entry, generation)
    assert (
        vs.insert_scoped_generation.await_args.args[0].metadata[
            "_quadkit_memory_generation"
        ]
        == generation
    )
    assert backend._owner_tokens["alice"][entry.id] == generation
    assert await backend.delete_versioned(entry.id, "alice", generation) is True
    assert vs.delete_scoped_versions.await_args.args == (
        {entry.id: generation},
        "alice",
        "memory",
    )
    vs.delete_scoped.assert_not_awaited()
    assert "alice" not in backend._owner_ids
    vs.delete_scoped_versions.return_value = Ok(0)
    assert await backend.delete_versioned(entry.id, "alice", generation) is False


@pytest.mark.asyncio
async def test_explicit_generation_requires_mode_and_no_fallback():
    from uuid import uuid4

    entry = make_entry(owner_id="alice", embedding=[0.5])
    token = uuid4().hex
    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.insert_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.replace_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock()
    for backend in (
        VectorMemoryBackend(vs),
        VectorMemoryBackend(
            vs,
            scoped_mutations=True,
            versioned_clear=True,
            fallback=_FakeFallbackStore(),
        ),
    ):
        with pytest.raises(ValueError, match="versioned"):
            await backend.create_versioned(entry, token)
        with pytest.raises(ValueError, match="versioned"):
            await backend.delete_versioned(entry.id, "alice", token)
    vs.insert_scoped_generation.assert_not_awaited()
    vs.delete_scoped_versions.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_generation_validation_and_failure_retains_hints():
    from uuid import uuid4

    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.insert_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.replace_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock()
    backend = VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    token = uuid4().hex
    for invalid in (None, "", "wrong", token.upper(), str(uuid4()), "0" * 32, True):
        with pytest.raises(ValueError, match="generation"):
            await backend.create_versioned(entry, invalid)
        with pytest.raises(ValueError, match="generation"):
            await backend.delete_versioned(entry.id, "alice", invalid)
    for id_, owner in (
        ("", "alice"),
        (entry.id, ""),
        (None, "alice"),
        (entry.id, None),
    ):
        with pytest.raises(ValueError, match="identity"):
            await backend.delete_versioned(id_, owner, token)
    vs.insert_scoped_generation.assert_not_awaited()
    vs.delete_scoped_versions.assert_not_awaited()
    vs.upsert_scoped.return_value = Ok(entry.id)
    await backend.create_versioned(entry, token)
    for response in (Ok(True), Ok(-1), Ok(2), Err(RuntimeError("secret"))):
        vs.delete_scoped_versions.return_value = response
        with pytest.raises(
            MemoryStoreError, match="Vector versioned delete failed"
        ) as exc:
            await backend.delete_versioned(entry.id, "alice", token)
        assert "secret" not in str(exc.value)
        assert backend._owner_tokens["alice"][entry.id] == token
    vs.delete_scoped_versions.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await backend.delete_versioned(entry.id, "alice", token)
    assert backend._owner_tokens["alice"][entry.id] == token


@pytest.mark.asyncio
async def test_explicit_generation_delete_preserves_local_replacement_hint():
    from uuid import uuid4

    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.insert_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.replace_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.delete_scoped = AsyncMock()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await finish.wait()
        return Ok(0)

    vs.delete_scoped_versions = AsyncMock(side_effect=delayed)
    backend = VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    vs.upsert_scoped.return_value = Ok(entry.id)
    first, second = uuid4().hex, uuid4().hex
    await backend.create_versioned(entry, first)
    task = asyncio.create_task(backend.delete_versioned(entry.id, "alice", first))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        await backend.replace_versioned(entry, first, second)
    finally:
        finish.set()
        assert await asyncio.wait_for(task, 5) is False
    assert backend._owner_tokens["alice"][entry.id] == second


@pytest.mark.asyncio
async def test_conditional_versioned_writes_require_capability_and_check_acknowledgements():
    from uuid import uuid4

    vs = _FakeVectorStore()
    vs.upsert_scoped = AsyncMock()
    vs.delete_scoped = AsyncMock()
    vs.delete_scoped_versions = AsyncMock()
    backend = VectorMemoryBackend(vs, scoped_mutations=True, versioned_clear=True)
    entry = make_entry(owner_id="alice", embedding=[0.5])
    first, second = uuid4().hex, uuid4().hex
    with pytest.raises(ValueError, match="conditional versioned"):
        await backend.create_versioned(entry, first)
    vs.insert_scoped_generation = AsyncMock(return_value=Ok(True))
    vs.replace_scoped_generation = AsyncMock(return_value=Ok(False))
    assert await backend.create_versioned(entry, first) is True
    assert await backend.replace_versioned(entry, first, second) is False
    assert backend._owner_tokens["alice"][entry.id] == first
    with pytest.raises(ValueError, match="fresh"):
        await backend.replace_versioned(entry, first, first)
    for bad in (Ok(1), Ok(None), Err(RuntimeError("secret"))):
        vs.replace_scoped_generation.return_value = bad
        with pytest.raises(MemoryStoreError, match="outcome unknown") as exc:
            await backend.replace_versioned(entry, first, second)
        assert "secret" not in str(exc.value)
        assert backend._owner_tokens["alice"][entry.id] == first
    vs.replace_scoped_generation.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await backend.replace_versioned(entry, first, second)
    assert backend._owner_tokens["alice"][entry.id] == first
    vs.upsert_scoped.assert_not_awaited()
