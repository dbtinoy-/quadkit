"""Atomic conditional document adaptation and acknowledgement boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.ai.vector import Document
from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter


def document():
    return Document(
        id="id",
        text="value",
        metadata={
            "owner_id": "alice",
            "collection": "memory",
            "_quadkit_memory_generation": "new",
        },
        embedding=[1, 0, 0],
    )


@pytest.mark.asyncio
async def test_conditional_adapter_checks_input_and_acknowledgements():
    adapter = DocumentVectorStoreAdapter(object(), object(), "mem", 3)
    doc = document()
    assert (await adapter.insert_scoped_generation(doc, "alice", "memory")).is_err()
    col = SimpleNamespace(
        insert_scoped_generation=AsyncMock(return_value=True),
        replace_scoped_generation=AsyncMock(return_value=False),
    )
    adapter._collection = col
    assert (
        await adapter.insert_scoped_generation(doc, "alice", "memory")
    ).unwrap() is True
    assert (
        await adapter.replace_scoped_generation(doc, "alice", "memory", "old")
    ).unwrap() is False
    assert (await adapter.insert_scoped_generation(doc, "bob", "memory")).is_err()
    assert (
        await adapter.replace_scoped_generation(doc, "alice", "memory", "")
    ).is_err()
    # NOTE: a non-bool acknowledgement (e.g. `1`) violates the `-> bool`
    # backend contract and is rejected statically (warn_unreachable); the
    # adapter no longer defends against it at runtime.
    col.insert_scoped_generation.side_effect = RuntimeError("private")
    result = await adapter.insert_scoped_generation(doc, "alice", "memory")
    assert result.is_err()
    assert "private" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_conditional_adapter_rejects_document_mutation_during_embedding():
    started, finish = asyncio.Event(), asyncio.Event()

    class Embedder:
        async def embed(self, texts):
            started.set()
            await finish.wait()
            return [[1, 0, 0]]

    adapter = DocumentVectorStoreAdapter(object(), Embedder(), "mem", 3)
    col = SimpleNamespace(insert_scoped_generation=AsyncMock(return_value=True))
    adapter._collection = col
    original = document()
    doc = Document(id=original.id, text=original.text, metadata=original.metadata)
    task = asyncio.create_task(adapter.insert_scoped_generation(doc, "alice", "memory"))
    await asyncio.wait_for(started.wait(), 5)
    try:
        doc.metadata["_quadkit_memory_generation"] = "changed"
    finally:
        finish.set()
        result = await asyncio.wait_for(task, 5)
    assert result.is_err()
    col.insert_scoped_generation.assert_not_awaited()
