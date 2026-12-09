"""Opt-in live pgvector memory search; use a disposable DB (creates extension)."""

from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_PGVECTOR_URL"),
        reason="disposable PostgreSQL with pgvector required",
    ),
]


async def test_search_scope_with_real_pgvector():
    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    async def embed(_text):
        return [1.0, 0.0, 0.0]

    class UnusedEmbedder:
        pass  # precomputed vectors and backend embed_fn avoid network access

    name = "test_mem_" + uuid4().hex
    provider = PostgresProvider(os.environ["QUADKIT_TEST_PGVECTOR_URL"])
    store = PgVectorStore(provider)
    await store.connect()
    adapter = DocumentVectorStoreAdapter(store, UnusedEmbedder(), name, 3)
    try:
        await adapter.connect()
        backend = VectorMemoryBackend(adapter, embed_fn=embed)
        for owner in ("alice", "bob"):
            await backend.store(
                MemoryEntry(
                    id=owner,
                    owner_id=owner,
                    content=owner + " secret",
                    role="user",
                    timestamp=datetime.now(UTC),
                    embedding=[1.0, 0.0, 0.0],
                )
            )
        hits = await backend.retrieve(MemoryQuery(owner_id="alice", query="q"))
        assert [(hit.entry.owner_id, hit.entry.content) for hit in hits] == [
            ("alice", "alice secret")
        ]
        with pytest.raises(MemoryStoreError, match="reserved"):
            await backend.retrieve(
                MemoryQuery(owner_id="alice", query="q", filters={"owner_id": "bob"})
            )
    finally:
        await store.delete_collection(name)
        await store.disconnect()


async def test_clear_lost_delete_reply_retains_local_retry_hint():
    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.result import Err
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    provider = PostgresProvider(url)
    store = PgVectorStore(provider)
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    class LostDeleteReply:
        def __init__(self):
            self.lose_reply = True

        async def add(self, documents):
            return await adapter.add(documents)

        async def delete(self, ids):
            result = await adapter.delete(ids)
            if self.lose_reply:
                self.lose_reply = False
                assert result.is_ok()
                return Err(RuntimeError("simulated lost response"))
            return result

    try:
        await adapter.connect()
        backend = VectorMemoryBackend(LostDeleteReply())
        await backend.store(
            MemoryEntry(
                id="entry",
                owner_id="alice",
                content="secret",
                role="user",
                timestamp=datetime.now(UTC),
                embedding=[1.0, 0.0, 0.0],
            )
        )
        with pytest.raises(MemoryStoreError, match="Vector clear failed"):
            await backend.clear("alice")
        assert backend._owner_ids["alice"] == {"entry"}
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 0
        # The operation already committed; retry is only safe after external
        # reconciliation and writer fencing, neither is provided by the adapter.
        await backend.clear("alice")
        assert "alice" not in backend._owner_ids
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("scoped", [False, True])
async def test_local_index_does_not_fence_concurrent_same_id_delete(scoped):
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    provider = PostgresProvider(url)
    store = PgVectorStore(provider)
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    entered, proceed = asyncio.Event(), asyncio.Event()

    class DelayedDelete:
        async def add(self, documents):
            return await adapter.add(documents)

        async def upsert_scoped(self, document, owner, namespace):
            return await adapter.upsert_scoped(document, owner, namespace)

        async def delete(self, ids):
            entered.set()
            await proceed.wait()
            return await adapter.delete(ids)

        async def delete_scoped(self, ids, owner, namespace):
            entered.set()
            await proceed.wait()
            return await adapter.delete_scoped(ids, owner, namespace)

    try:
        await adapter.connect()
        backend = VectorMemoryBackend(DelayedDelete(), scoped_mutations=scoped)
        entry = MemoryEntry(
            id="entry",
            owner_id="alice",
            content="secret",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1.0, 0.0, 0.0],
        )
        await backend.store(entry)
        task = asyncio.create_task(backend.clear("alice"))
        await entered.wait()
        try:
            await backend.store(entry)
        finally:
            proceed.set()
            await task
        # The new local generation remains tracked, but the database deletion
        # raced after the replacement. Local tracking cannot fence mutations.
        assert backend._owner_ids["alice"] == {"entry"}
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 0
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_custom_vector_store_wired_through_real_memory_module():
    from quadkit import Application
    from quadkit.ai.memory import MemoryModule
    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.config import MemoryConfig
    from quadkit.ai.memory.retrieval.retriever import MemoryRetriever
    from quadkit.contracts.ai.memory import (
        EpisodicMemoryProtocol,
        MemoryEntry,
        MemoryQuery,
        MemoryStoreProtocol,
    )
    from quadkit.di.module import Module, module
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    async def embed(_text):
        return [1.0, 0.0, 0.0]

    name = "test_mem_" + uuid4().hex
    provider = PostgresProvider(os.environ["QUADKIT_TEST_PGVECTOR_URL"])
    store = PgVectorStore(provider)
    await store.connect()
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    first = VectorMemoryBackend(adapter, embed_fn=embed)
    second = VectorMemoryBackend(adapter, embed_fn=embed)

    @module(
        imports=[
            MemoryModule.configure(
                MemoryConfig(default_backend="custom"),
                enable_consolidation=False,
                store=first,
            )
        ]
    )
    class FirstHost(Module):
        pass

    @module(
        imports=[
            MemoryModule.configure(
                MemoryConfig(default_backend="custom"),
                enable_consolidation=False,
                store=second,
            )
        ]
    )
    class SecondHost(Module):
        pass

    entry = MemoryEntry(
        id="one",
        owner_id="alice",
        content="persisted",
        role="user",
        timestamp=datetime.now(UTC),
        embedding=[1.0, 0.0, 0.0],
    )
    try:
        await adapter.connect()
        async with Application.boot(modules=[FirstHost]) as app:
            assert await app.container.resolve(MemoryStoreProtocol) is first
            episodic = await app.container.resolve(EpisodicMemoryProtocol)
            await episodic.record(entry)
        async with Application.boot(modules=[SecondHost]) as app:
            assert await app.container.resolve(MemoryStoreProtocol) is second
            retriever = await app.container.resolve(MemoryRetriever)
            result = await retriever.retrieve(MemoryQuery(owner_id="alice", query="q"))
            assert [(hit.entry.id, hit.entry.content) for hit in result] == [
                ("one", "persisted")
            ]
    finally:
        await store.delete_collection(name)
        await store.disconnect()


async def test_scoped_mutations_reject_foreign_id_and_handle_cold_process():
    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    async def embed(_text):
        return [1.0, 0.0, 0.0]

    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(os.environ["QUADKIT_TEST_PGVECTOR_URL"]))
    await store.connect()
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    try:
        await adapter.connect()
        alice = VectorMemoryBackend(adapter, embed_fn=embed, scoped_mutations=True)
        bob = VectorMemoryBackend(adapter, embed_fn=embed, scoped_mutations=True)
        entry = MemoryEntry(
            id="same",
            owner_id="alice",
            content="secret",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1.0, 0.0, 0.0],
        )
        await alice.store(entry)
        with pytest.raises(MemoryStoreError):
            await bob.store(
                MemoryEntry(
                    id="same",
                    owner_id="bob",
                    content="overwrite",
                    role="user",
                    timestamp=datetime.now(UTC),
                    embedding=[1.0, 0.0, 0.0],
                )
            )
        await bob.delete("same", "bob")
        assert [
            h.entry.content
            for h in await alice.retrieve(MemoryQuery(owner_id="alice", query="q"))
        ] == ["secret"]
        # A new backend instance can delete its owner's entry without a local index.
        cold = VectorMemoryBackend(adapter, embed_fn=embed, scoped_mutations=True)
        await cold.delete("same", "alice")
        assert await alice.retrieve(MemoryQuery(owner_id="alice", query="q")) == []
    finally:
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("operation", ["delete", "upsert"])
async def test_scoped_mutation_rechecks_owner_after_blocked_row_changes(operation):
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.serialization.backends.json import dumps_str, loads
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    admin = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    task = None
    tx = None
    try:
        await adapter.connect()
        backend = VectorMemoryBackend(adapter, scoped_mutations=True)
        entry = MemoryEntry(
            id="entry",
            owner_id="alice",
            content="old",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1.0, 0.0, 0.0],
        )
        await backend.store(entry)
        tx = admin.transaction()
        await tx.start()
        await admin.execute(
            f'UPDATE "{name}" SET metadata=$1::jsonb, content=$2 WHERE id=$3',
            dumps_str({"owner_id": "bob", "collection": "memory"}),
            "bob-content",
            "entry",
        )
        if operation == "delete":
            task = asyncio.create_task(backend.delete("entry", "alice"))
        else:
            task = asyncio.create_task(backend.store(entry))

        async def wait_for_lock():
            while not await admin.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE $1 = ANY(pg_blocking_pids(pid)) AND query LIKE $2)",
                admin.get_server_pid(),
                f'%"{name}"%',
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_lock(), 5)
        assert not task.done()
        await tx.commit()
        tx = None
        if operation == "upsert":
            with pytest.raises(MemoryStoreError, match="Vector add failed"):
                await asyncio.wait_for(task, 5)
        else:
            await asyncio.wait_for(task, 5)
        row = await admin.fetchrow(
            f'SELECT metadata, content FROM "{name}" WHERE id=$1', "entry"
        )
        assert loads(row["metadata"])["owner_id"] == "bob"
        assert row["content"] == "bob-content"
    finally:
        if tx is not None:
            await tx.rollback()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await admin.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_scoped_mutations_reject_missing_or_wrong_json_scope_and_namespace():
    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.contracts.data.vector import VectorRecord
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(os.environ["QUADKIT_TEST_PGVECTOR_URL"]))
    await store.connect()
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    try:
        await adapter.connect()
        col = await store.get_collection(name)
        invalid = [
            VectorRecord(id="missing", vector=[1, 0, 0], metadata={}),
            VectorRecord(
                id="number",
                vector=[1, 0, 0],
                metadata={"owner_id": 123, "collection": "memory"},
            ),
            VectorRecord(
                id="namespace",
                vector=[1, 0, 0],
                metadata={"owner_id": "123", "collection": "other"},
            ),
        ]
        await col.upsert(invalid)
        backend = VectorMemoryBackend(adapter, scoped_mutations=True)
        for record in invalid:
            entry = MemoryEntry(
                id=record.id,
                owner_id="123",
                content="new",
                role="user",
                timestamp=datetime.now(UTC),
                embedding=[1, 0, 0],
            )
            with pytest.raises(MemoryStoreError):
                await backend.store(entry)
            await backend.delete(record.id, "123")
        assert {r.id for r in await col.get([r.id for r in invalid])} == {
            r.id for r in invalid
        }
    finally:
        await store.delete_collection(name)
        await store.disconnect()


async def test_competing_scoped_creates_have_one_owner():
    import asyncio

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    first_store = PgVectorStore(PostgresProvider(url))
    second_store = PgVectorStore(PostgresProvider(url))
    await first_store.connect()
    await second_store.connect()
    first = DocumentVectorStoreAdapter(first_store, object(), name, 3)
    second = DocumentVectorStoreAdapter(second_store, object(), name, 3)
    try:
        await first.connect()
        await second.connect()
        backends = [
            VectorMemoryBackend(first, scoped_mutations=True),
            VectorMemoryBackend(second, scoped_mutations=True),
        ]
        entries = [
            MemoryEntry(
                id="same",
                owner_id=owner,
                content=owner,
                role="user",
                timestamp=datetime.now(UTC),
                embedding=[1, 0, 0],
            )
            for owner in ("alice", "bob")
        ]
        outcomes = await asyncio.gather(
            *(
                backend.store(entry)
                for backend, entry in zip(backends, entries, strict=True)
            ),
            return_exceptions=True,
        )
        assert sum(outcome is None for outcome in outcomes) == 1
        col = await first_store.get_collection(name)
        records = await col.get(["same"])
        winner = entries[outcomes.index(None)].owner_id
        assert len(records) == 1
        assert records[0].metadata["owner_id"] == winner
        assert records[0].content == winner
    finally:
        await first_store.delete_collection(name)
        await second_store.disconnect()
        await first_store.disconnect()


async def test_scoped_mutations_lost_reply_can_follow_committed_write_and_delete():
    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.result import Err
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    class LostReply:
        lose_upsert = True
        lose_delete = True

        async def upsert_scoped(self, document, owner_id, namespace):
            result = await adapter.upsert_scoped(document, owner_id, namespace)
            if self.lose_upsert:
                self.lose_upsert = False
                assert result.is_ok()
                return Err(RuntimeError("private"))
            return result

        async def delete_scoped(self, ids, owner_id, namespace):
            result = await adapter.delete_scoped(ids, owner_id, namespace)
            if self.lose_delete:
                self.lose_delete = False
                assert result.is_ok()
                return Err(RuntimeError("private"))
            return result

    try:
        await adapter.connect()
        backend = VectorMemoryBackend(LostReply(), scoped_mutations=True)
        entry = MemoryEntry(
            id="id",
            owner_id="alice",
            content="data",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )
        with pytest.raises(MemoryStoreError, match="Vector add failed"):
            await backend.store(entry)
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 1
        assert not backend._owner_ids  # write succeeded but no index was recorded
        await backend.store(entry)
        with pytest.raises(MemoryStoreError, match="Vector clear failed"):
            await backend.clear("alice")
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 0
        assert backend._owner_ids["alice"] == {"id"}
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_versioned_clear_preserves_newer_same_scope_write_from_another_backend():
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    first_store = PgVectorStore(PostgresProvider(url))
    second_store = PgVectorStore(PostgresProvider(url))
    await first_store.connect()
    await second_store.connect()
    observer = await asyncpg.connect(url)
    first = DocumentVectorStoreAdapter(first_store, object(), name, 3)
    second = DocumentVectorStoreAdapter(second_store, object(), name, 3)
    entered, proceed = asyncio.Event(), asyncio.Event()

    class DelayedClear:
        async def upsert_scoped(self, document, owner, namespace):
            return await first.upsert_scoped(document, owner, namespace)

        async def delete_scoped(self, ids, owner, namespace):
            return await first.delete_scoped(ids, owner, namespace)

        async def delete_scoped_versions(self, versions, owner, namespace):
            entered.set()
            await proceed.wait()
            return await first.delete_scoped_versions(versions, owner, namespace)

    task = None
    try:
        await first.connect()
        await second.connect()
        old = VectorMemoryBackend(
            DelayedClear(), scoped_mutations=True, versioned_clear=True
        )
        new = VectorMemoryBackend(second, scoped_mutations=True, versioned_clear=True)

        def entry(content):
            return MemoryEntry(
                id="same",
                owner_id="alice",
                content=content,
                role="user",
                timestamp=datetime.now(UTC),
                embedding=[1, 0, 0],
            )

        await old.store(entry("old"))
        task = asyncio.create_task(old.clear("alice"))
        await asyncio.wait_for(entered.wait(), 5)
        await new.store(entry("new"))
        proceed.set()
        await asyncio.wait_for(task, 5)
        assert (
            await observer.fetchval(f'SELECT content FROM "{name}" WHERE id=$1', "same")
            == "new"
        )
    finally:
        proceed.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await observer.close()
        await first_store.delete_collection(name)
        await second_store.disconnect()
        await first_store.disconnect()


async def test_versioned_clear_rechecks_generation_after_row_lock_wait():
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.serialization.backends.json import dumps_str
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    admin = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    tx = None
    task = None
    try:
        await adapter.connect()
        backend = VectorMemoryBackend(
            adapter, scoped_mutations=True, versioned_clear=True
        )
        await backend.store(
            MemoryEntry(
                id="id",
                owner_id="alice",
                content="old",
                role="user",
                timestamp=datetime.now(UTC),
                embedding=[1, 0, 0],
            )
        )
        tx = admin.transaction()
        await tx.start()
        await admin.execute(
            f'UPDATE "{name}" SET metadata=$1::jsonb, content=$2 WHERE id=$3',
            dumps_str(
                {
                    "owner_id": "alice",
                    "collection": "memory",
                    "_quadkit_memory_generation": "new-version",
                }
            ),
            "new",
            "id",
        )
        task = asyncio.create_task(backend.clear("alice"))

        async def wait_for_lock():
            while not await admin.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE $1 = ANY(pg_blocking_pids(pid)) AND query LIKE $2)",
                admin.get_server_pid(),
                f'%"{name}"%',
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_lock(), 5)
        assert not task.done()
        await tx.commit()
        tx = None
        await asyncio.wait_for(task, 5)
        assert (
            await admin.fetchval(f'SELECT content FROM "{name}" WHERE id=$1', "id")
            == "new"
        )
    finally:
        if tx is not None:
            await tx.rollback()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await admin.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_versioned_clear_retry_does_not_delete_replacement_after_lost_reply():
    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.result import Err
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    class LostReply:
        lose = True

        async def upsert_scoped(self, document, owner, namespace):
            return await adapter.upsert_scoped(document, owner, namespace)

        async def delete_scoped(self, ids, owner, namespace):
            return await adapter.delete_scoped(ids, owner, namespace)

        async def delete_scoped_versions(self, versions, owner, namespace):
            result = await adapter.delete_scoped_versions(versions, owner, namespace)
            if self.lose:
                self.lose = False
                assert result.is_ok()
                return Err(RuntimeError("lost reply"))
            return result

    def entry(content):
        return MemoryEntry(
            id="same",
            owner_id="alice",
            content=content,
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )

    try:
        await adapter.connect()
        old = VectorMemoryBackend(
            LostReply(), scoped_mutations=True, versioned_clear=True
        )
        new = VectorMemoryBackend(adapter, scoped_mutations=True, versioned_clear=True)
        await old.store(entry("old"))
        with pytest.raises(MemoryStoreError, match="Vector clear failed"):
            await old.clear("alice")
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 0
        assert old._owner_ids["alice"] == {"same"}
        await new.store(entry("new"))
        await old.clear("alice")
        assert (
            await observer.fetchval(f'SELECT content FROM "{name}" WHERE id=$1', "same")
            == "new"
        )
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_versioned_clear_out_of_order_write_reply_can_leave_unindexed_record():
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    committed, finish = asyncio.Event(), asyncio.Event()

    class DelayedFirstReply:
        async def upsert_scoped(self, document, owner, namespace):
            result = await adapter.upsert_scoped(document, owner, namespace)
            if document.text == "old":
                assert result.is_ok()
                committed.set()
                await finish.wait()
            return result

        async def delete_scoped(self, ids, owner, namespace):
            return await adapter.delete_scoped(ids, owner, namespace)

        async def delete_scoped_versions(self, versions, owner, namespace):
            return await adapter.delete_scoped_versions(versions, owner, namespace)

    def entry(content):
        return MemoryEntry(
            id="id",
            owner_id="alice",
            content=content,
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )

    task = None
    try:
        await adapter.connect()
        backend = VectorMemoryBackend(
            DelayedFirstReply(), scoped_mutations=True, versioned_clear=True
        )
        task = asyncio.create_task(backend.store(entry("old")))
        await asyncio.wait_for(committed.wait(), 5)
        await backend.store(entry("new"))
        finish.set()
        await asyncio.wait_for(task, 5)
        await backend.clear("alice")
        assert (
            await observer.fetchval(f'SELECT content FROM "{name}" WHERE id=$1', "id")
            == "new"
        )
        assert "alice" not in backend._owner_ids  # stale reply replaced the local hint
    finally:
        finish.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_explicit_generation_delete_survives_restart_and_preserves_replacements():
    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    def entry(owner, content):
        return MemoryEntry(
            id="same",
            owner_id=owner,
            content=content,
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )

    try:
        await adapter.connect()
        a = VectorMemoryBackend(adapter, scoped_mutations=True, versioned_clear=True)
        b = VectorMemoryBackend(adapter, scoped_mutations=True, versioned_clear=True)
        old, new = uuid4().hex, uuid4().hex
        await a.create_versioned(entry("alice", "old"), old)
        assert await b.replace_versioned(entry("alice", "new"), old, new) is True
        # A restart has no local index but can use the caller's durable token.
        restarted = VectorMemoryBackend(
            adapter, scoped_mutations=True, versioned_clear=True
        )
        assert await restarted.delete_versioned("same", "alice", old) is False
        assert await restarted.delete_versioned("same", "bob", new) is False
        assert (
            await restarted.create_versioned(entry("bob", "foreign"), uuid4().hex)
            is False
        )
        assert (
            await observer.fetchval(f'SELECT content FROM "{name}" WHERE id=$1', "same")
            == "new"
        )
        assert await restarted.delete_versioned("same", "alice", new) is True
        assert await restarted.delete_versioned("same", "alice", new) is False
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 0
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("operation", ["store", "delete"])
@pytest.mark.parametrize("outcome", ["error", "cancel"])
async def test_explicit_generation_unknown_reply_after_commit(operation, outcome):
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.result import Err
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    class LostReply:
        async def upsert_scoped(self, document, owner, namespace):
            result = await adapter.upsert_scoped(document, owner, namespace)
            if operation == "store":
                assert result.is_ok()
                if outcome == "cancel":
                    raise asyncio.CancelledError
                return Err(RuntimeError("private write response"))
            return result

        async def insert_scoped_generation(self, document, owner, namespace):
            result = await adapter.insert_scoped_generation(document, owner, namespace)
            if operation == "store":
                assert result.is_ok()
                if outcome == "cancel":
                    raise asyncio.CancelledError
                return Err(RuntimeError("private write response"))
            return result

        async def replace_scoped_generation(self, document, owner, namespace, expected):
            return await adapter.replace_scoped_generation(
                document, owner, namespace, expected
            )

        async def delete_scoped(self, ids, owner, namespace):
            return await adapter.delete_scoped(ids, owner, namespace)

        async def delete_scoped_versions(self, versions, owner, namespace):
            result = await adapter.delete_scoped_versions(versions, owner, namespace)
            if operation == "delete":
                assert result.is_ok()
                if outcome == "cancel":
                    raise asyncio.CancelledError
                return Err(RuntimeError("private delete response"))
            return result

    try:
        await adapter.connect()
        backend = VectorMemoryBackend(
            LostReply(), scoped_mutations=True, versioned_clear=True
        )
        entry = MemoryEntry(
            id="same",
            owner_id="alice",
            content="old",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )
        token = uuid4().hex  # caller retains token even if the response is lost
        if operation == "delete":
            await backend.create_versioned(entry, token)
        expected = asyncio.CancelledError if outcome == "cancel" else MemoryStoreError
        call = (
            backend.create_versioned(entry, token)
            if operation == "store"
            else backend.delete_versioned("same", "alice", token)
        )
        with pytest.raises(expected) as exc:
            await call
        assert "private" not in str(exc.value)
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == (
            1 if operation == "store" else 0
        )
        # The host reconciles independently; a stale conditional delete cannot
        # remove a different generation inserted after the unknown response.
        replacement = VectorMemoryBackend(
            adapter, scoped_mutations=True, versioned_clear=True
        )
        new = uuid4().hex
        await replacement.replace_versioned(
            entry, token, new
        ) if operation == "store" else await replacement.create_versioned(entry, new)
        assert await replacement.delete_versioned("same", "alice", token) is False
        assert (
            await observer.fetchval(
                f"SELECT metadata ->> '_quadkit_memory_generation' FROM \"{name}\" WHERE id=$1",
                "same",
            )
            == new
        )
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("action", ["delete", "replace"])
async def test_explicit_generation_mutation_rechecks_after_row_lock_wait(action):
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    admin = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)
    tx = task = None
    try:
        await adapter.connect()
        backend = VectorMemoryBackend(
            adapter, scoped_mutations=True, versioned_clear=True
        )
        entry = MemoryEntry(
            id="id",
            owner_id="alice",
            content="old",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )
        old, new = uuid4().hex, uuid4().hex
        await backend.create_versioned(entry, old)
        tx = admin.transaction()
        await tx.start()
        await admin.execute(
            f"UPDATE \"{name}\" SET metadata=jsonb_set(metadata, '{{_quadkit_memory_generation}}', to_jsonb($1::text)), content=$2 WHERE id=$3",
            new,
            "new",
            "id",
        )
        call = (
            backend.delete_versioned("id", "alice", old)
            if action == "delete"
            else backend.replace_versioned(entry, old, uuid4().hex)
        )
        task = asyncio.create_task(call)

        async def wait_for_lock():
            while not await admin.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)) AND query LIKE $2)",
                admin.get_server_pid(),
                f'%"{name}"%',
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_lock(), 5)
        await tx.commit()
        tx = None
        assert await asyncio.wait_for(task, 5) is False
        assert (
            await admin.fetchval(f'SELECT content FROM "{name}" WHERE id=$1', "id")
            == "new"
        )
    finally:
        if tx is not None:
            await tx.rollback()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await admin.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_conditional_generation_competing_create_and_replace():
    import asyncio

    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    stores = [PgVectorStore(PostgresProvider(url)) for _ in range(2)]
    for store in stores:
        await store.connect()
    admin = await asyncpg.connect(url)
    adapters = [
        DocumentVectorStoreAdapter(store, object(), name, 3) for store in stores
    ]
    try:
        await adapters[0].connect()
        await adapters[1].connect()
        a, b = [
            VectorMemoryBackend(adapter, scoped_mutations=True, versioned_clear=True)
            for adapter in adapters
        ]

        def entry(owner, content):
            return MemoryEntry(
                id="shared",
                owner_id=owner,
                content=content,
                role="user",
                timestamp=datetime.now(UTC),
                embedding=[1, 0, 0],
            )

        tokens = [uuid4().hex, uuid4().hex]
        results = await asyncio.gather(
            a.create_versioned(entry("alice", "a"), tokens[0]),
            b.create_versioned(entry("alice", "b"), tokens[1]),
        )
        assert sorted(results) == [False, True]
        initial = tokens[results.index(True)]
        new_tokens = [uuid4().hex, uuid4().hex]
        outcomes = await asyncio.gather(
            a.replace_versioned(
                entry("alice", "replacement-a"), initial, new_tokens[0]
            ),
            b.replace_versioned(
                entry("alice", "replacement-b"), initial, new_tokens[1]
            ),
        )
        assert sorted(outcomes) == [False, True]
        winner = new_tokens[outcomes.index(True)]
        row = await admin.fetchrow(
            f"SELECT content, metadata ->> '_quadkit_memory_generation' AS generation FROM \"{name}\" WHERE id=$1",
            "shared",
        )
        assert row["generation"] == winner
        assert row["content"] == ("replacement-a" if outcomes[0] else "replacement-b")
        assert (
            await a.replace_versioned(entry("bob", "foreign"), winner, uuid4().hex)
            is False
        )
        assert (
            await b.replace_versioned(entry("alice", "stale"), initial, uuid4().hex)
            is False
        )
        assert await a.delete_versioned("shared", "alice", initial) is False
        assert await b.delete_versioned("shared", "alice", winner) is True
    finally:
        await admin.close()
        await stores[0].delete_collection(name)
        for store in stores:
            await store.disconnect()


async def test_conditional_generation_lost_replace_reply_committed():
    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.ai.memory.exceptions import MemoryStoreError
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.result import Err
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    store = PgVectorStore(PostgresProvider(url))
    await store.connect()
    admin = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    class LostReply:
        async def upsert_scoped(self, document, owner, namespace):
            return await adapter.upsert_scoped(document, owner, namespace)

        async def delete_scoped(self, ids, owner, namespace):
            return await adapter.delete_scoped(ids, owner, namespace)

        async def delete_scoped_versions(self, versions, owner, namespace):
            return await adapter.delete_scoped_versions(versions, owner, namespace)

        async def insert_scoped_generation(self, document, owner, namespace):
            return await adapter.insert_scoped_generation(document, owner, namespace)

        async def replace_scoped_generation(self, document, owner, namespace, expected):
            result = await adapter.replace_scoped_generation(
                document, owner, namespace, expected
            )
            assert result.is_ok()
            assert result.unwrap() is True
            return Err(RuntimeError("sensitive lost reply"))

    try:
        await adapter.connect()
        backend = VectorMemoryBackend(
            LostReply(), scoped_mutations=True, versioned_clear=True
        )
        entry = MemoryEntry(
            id="id",
            owner_id="alice",
            content="value",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )
        old, new = uuid4().hex, uuid4().hex
        assert await backend.create_versioned(entry, old) is True
        with pytest.raises(MemoryStoreError, match="outcome unknown") as exc:
            await backend.replace_versioned(entry, old, new)
        assert "sensitive" not in str(exc.value)
        assert (
            await admin.fetchval(
                f"SELECT metadata ->> '_quadkit_memory_generation' FROM \"{name}\" WHERE id=$1",
                "id",
            )
            == new
        )
        assert backend._owner_tokens["alice"]["id"] == old
        observer = VectorMemoryBackend(
            adapter, scoped_mutations=True, versioned_clear=True
        )
        assert await observer.replace_versioned(entry, old, uuid4().hex) is False
        assert await observer.delete_versioned("id", "alice", old) is False
        assert await observer.delete_versioned("id", "alice", new) is True
    finally:
        await admin.close()
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("operation", ["create", "replace", "delete"])
async def test_conditional_generation_ack_does_not_prove_outer_commit(operation):
    import asyncpg

    from quadkit.ai.memory.backends.vector import VectorMemoryBackend
    from quadkit.contracts.ai.memory import MemoryEntry
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    name = "test_mem_" + uuid4().hex
    provider = PostgresProvider(url)
    store = PgVectorStore(provider)
    await store.connect()
    observer = await asyncpg.connect(url)
    adapter = DocumentVectorStoreAdapter(store, object(), name, 3)

    class AbortTransactionError(Exception):
        pass

    try:
        await adapter.connect()
        backend = VectorMemoryBackend(
            adapter, scoped_mutations=True, versioned_clear=True
        )
        entry = MemoryEntry(
            id="id",
            owner_id="alice",
            content="value",
            role="user",
            timestamp=datetime.now(UTC),
            embedding=[1, 0, 0],
        )
        old, new = uuid4().hex, uuid4().hex
        if operation != "create":
            assert await backend.create_versioned(entry, old) is True

        async def abort():
            async with provider.transaction():
                if operation == "create":
                    acknowledged = await backend.create_versioned(entry, new)
                elif operation == "replace":
                    acknowledged = await backend.replace_versioned(entry, old, new)
                else:
                    acknowledged = await backend.delete_versioned("id", "alice", old)
                assert acknowledged is True
                raise AbortTransactionError

        with pytest.raises(AbortTransactionError):
            await abort()
        actual = await observer.fetchval(
            f"SELECT metadata ->> '_quadkit_memory_generation' FROM \"{name}\" WHERE id=$1",
            "id",
        )
        assert actual == (None if operation == "create" else old)
        # Local hints are not rolled back with the host transaction.
        assert backend._owner_tokens.get("alice", {}).get("id") == (
            None if operation == "delete" else new
        )
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()
