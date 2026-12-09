"""Pipeline checkpoint round trip through a standalone Redis backend."""

import os
from uuid import uuid4

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.primitives.pipeline import PipelineContext
from quadkit.result import Err, Ok
from quadkit.workflow.pipeline.executor import Pipeline
from quadkit.workflow.pipeline.steps import FunctionStep


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pipeline_redis_resume_mismatch_and_clear():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    prefix = f"pipeline-checkpoint-{uuid4().hex}"
    store = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    calls = []
    fail = True

    async def a(ctx):
        calls.append("a")
        return Ok({"value": 42})

    async def b(ctx):
        calls.append("b")
        return Err(ValueError("retry")) if fail else Ok(2)

    p = Pipeline("p", [FunctionStep("a", a), FunctionStep("b", b, ["a"])], store)
    args = {"checkpoint_id": "operation", "checkpoint_version": "v1"}
    try:
        assert (
            await p.execute(PipelineContext("p", metadata={"x": 1}), **args)
        ).is_err()
        calls.clear()
        assert (
            await p.execute(PipelineContext("p", metadata={"x": 2}), **args)
        ).is_err()
        assert calls == []
        fail = False
        result = await p.execute(PipelineContext("p", metadata={"x": 1}), **args)
        assert result.unwrap().get_step_result("a") == {"value": 42}
        assert calls == ["b"]
        calls.clear()
        assert (
            await p.execute(PipelineContext("p", metadata={"x": 1}), **args)
        ).is_ok()
        assert calls == ["a", "b"]
    finally:
        async for key in client.scan_iter(match=f"{prefix}:*"):
            await client.delete(key)
        await client.aclose()
