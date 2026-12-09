"""PostgreSQL provider round-trip and scoped content checkpoint listing."""

from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest

from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.workflow.checkpoint.store_database import DatabaseContentCheckpointStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
    reason="QUADKIT_TEST_POSTGRES_URL is required",
)
async def test_postgres_scoped_checkpoint_listing():
    table = f"content_v2_{uuid4().hex}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    try:
        store = DatabaseContentCheckpointStore(provider, table_name=table)
        keys = [
            ContentCheckpointKey("x%_|", tenant, b"a" * 32, b"b" * 32)
            for tenant in (None, "", "_global", "a|b")
        ]
        keys.append(ContentCheckpointKey("xZZ|", "a|b", b"a" * 32, b"b" * 32))
        entry = ContentCheckpointEntry({"ok": True}, None, datetime.now(UTC), "1", 1)
        for key in keys:
            await store.set(key, entry)
        assert set(await store.list_by_stage("x%_|")) == set(keys[:-1])
        assert list(await store.list_by_stage("x%_|", "")) == [keys[1]]
        assert (await store.get(keys[0])).output == {"ok": True}
        await store.evict(keys[0])
        assert await store.get(keys[0]) is None
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 - generated identifier
        await provider.disconnect()
