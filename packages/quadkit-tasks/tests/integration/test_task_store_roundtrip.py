"""Task stores against real cache and SQLite providers."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from quadkit.tasks.models.job import JobResult
from quadkit.tasks.progress.cache_backend import CacheBackendProgressStore
from quadkit.tasks.progress.core import ProgressInfo
from quadkit.tasks.results.cache_backend import CacheBackendResultStore
from quadkit.tasks.workflows.core import (
    TaskChain,
    TaskStep,
    WorkflowResult,
    WorkflowStatus,
)
from quadkit.tasks.workflows.state import DatabaseWorkflowStateStore


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["memory", "redis"])
async def test_cache_result_and_progress_roundtrip(backend: str) -> None:
    """Actual cache Result envelopes and JSON encoding work across store instances."""
    from quadkit.cache.config import CacheOperationConfig

    prefix = f"qk-test-stores-{uuid4().hex}"
    client = None
    if backend == "redis":
        url = os.environ.get("QUADKIT_TEST_REDIS_URL")
        if not url:
            pytest.skip("QUADKIT_TEST_REDIS_URL is required")
        redis = pytest.importorskip("redis.asyncio")
        from quadkit.cache.backends.redis.backend import RedisCacheBackend
        from quadkit.cache.stores.redis_state import RedisStateStore

        client = redis.from_url(url)
        cache = RedisCacheBackend(
            RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
        )
    else:
        from quadkit.cache.backends.memory.backend import MemoryCacheBackend

        cache = MemoryCacheBackend(CacheOperationConfig(key_prefix=prefix))
    try:
        results = CacheBackendResultStore(cache)
        progress = CacheBackendProgressStore(cache)
        await results.store("id", JobResult.ok(data={"items": [1]}))
        await progress.save(
            ProgressInfo(job_id="id", current=1, total=2, metadata={"items": [2]})
        )
        other_results = CacheBackendResultStore(cache)
        other_progress = CacheBackendProgressStore(cache)
        result = await other_results.get("id")
        assert result is not None
        assert result.data == {"items": [1]}
        info = await other_progress.get("id")
        assert info is not None
        assert info.current == 1
        assert info.metadata == {"items": [2]}
        assert len(await other_results.get_completed()) == 1
        assert await other_results.get_completed(limit=0) == []
        assert await other_results.delete("id") is True
        await other_progress.delete("id")
        assert await other_results.get("id") is None
        assert await other_progress.get("id") is None
    finally:
        await cache.delete("quadkit:task:result:__index__")
        if client is not None:
            await client.aclose()


@pytest.mark.integration
async def test_sqlite_chain_resumes_from_checkpoint_and_lists_active(
    tmp_path: Path,
) -> None:
    """Stored step output feeds the next run; terminal partial state is not active."""
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "workflow.sqlite"))
    await db.connect()
    calls: list[str] = []
    should_fail = True

    async def first(value: str) -> str:
        calls.append("first")
        return value + ":first"

    async def second(value: str) -> str:
        nonlocal should_fail
        calls.append("second")
        if should_fail:
            raise ValueError("private error")
        return value + ":second"

    try:
        store = DatabaseWorkflowStateStore(db)
        steps = [TaskStep("first", first), TaskStep("second", second)]
        outcome = (
            await TaskChain(steps, state_store=store, workflow_id="id").execute("start")
        ).unwrap()
        assert outcome.status == WorkflowStatus.FAILED
        should_fail = False
        resumed = (
            await TaskChain(
                steps, state_store=DatabaseWorkflowStateStore(db), workflow_id="id"
            ).execute("different")
        ).unwrap()
        assert resumed.final_result == "start:first:second"
        assert calls == ["first", "second", "second"]
        await store.save_state(
            "partial", WorkflowResult("partial", WorkflowStatus.PARTIALLY_COMPLETED)
        )
        await store.save_state(
            "active", WorkflowResult("active", WorkflowStatus.RUNNING)
        )
        assert [summary.workflow_id for summary in await store.list_active()] == [
            "active"
        ]
    finally:
        await db.disconnect()


@pytest.mark.integration
async def test_sqlite_failed_checkpoint_can_repeat_side_effect(tmp_path: Path) -> None:
    """An executed step and its checkpoint are not a transaction."""
    from unittest.mock import AsyncMock, patch

    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.contracts.data import QueryResult
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "workflow.sqlite"))
    await db.connect()
    calls: list[str] = []

    async def effect(value: str) -> str:
        calls.append(value)
        return value

    try:
        store = DatabaseWorkflowStateStore(db)
        await store._ensure_table()
        failed = QueryResult([], 0, 0.0, False, "private database failure")
        with patch.object(db, "execute", new=AsyncMock(return_value=failed)):
            result = await TaskChain(
                [TaskStep("effect", effect)], state_store=store, workflow_id="id"
            ).execute("input")
        assert result.is_err()
        assert await store.load_state("id") is None
        resumed = await TaskChain(
            [TaskStep("effect", effect)], state_store=store, workflow_id="id"
        ).execute("input")
        assert resumed.is_ok()
        assert calls == ["input", "input"]
    finally:
        await db.disconnect()
