"""Bulk checkpoint round trips through the real Redis cache backend."""

import os
from uuid import uuid4

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.workflow.bulk.models import BulkOperationError
from quadkit.workflow.bulk.operation import BulkOperation
from quadkit.workflow.config import BulkOperationConfig


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redis_roundtrip_resume_and_clear():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    prefix = f"bulk-checkpoint-{uuid4().hex}"
    backend = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    calls = []

    async def process(batch):
        calls.extend(batch)
        return batch

    async def execute():
        op = BulkOperation(
            config=BulkOperationConfig(batch_size=1, max_concurrency=3),
            processor=process,
            checkpoint_store=backend,
        )
        return op, [
            item
            async for item in op.execute(
                [1, 2, 3], operation_id="op", checkpoint_version="v1"
            )
        ]

    try:
        _, first = await execute()
        assert len(first) == 3
        assert sorted(calls) == [1, 2, 3]
        calls.clear()
        operation, resumed = await execute()
        assert not resumed
        assert not calls
        mismatched = BulkOperation(
            config=BulkOperationConfig(batch_size=1),
            processor=process,
            checkpoint_store=backend,
        )
        with pytest.raises(BulkOperationError, match="checkpoint load failed"):
            [
                item
                async for item in mismatched.execute(
                    [1, 2, 4], operation_id="op", checkpoint_version="v1"
                )
            ]
        assert not calls
        await operation.clear_checkpoint("op")
        _, restarted = await execute()
        assert len(restarted) == 3
        assert sorted(calls) == [1, 2, 3]
    finally:
        await client.delete(f"{prefix}:quadkit:workflow:bulk:checkpoint:op")
        await client.aclose()
