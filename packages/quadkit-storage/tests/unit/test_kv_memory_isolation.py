"""Namespace identity and non-destructive health probes in memory KV."""

from __future__ import annotations

import pytest

from quadkit.storage.kv.memory import InMemoryKVStorage


@pytest.mark.asyncio
async def test_namespaces_and_delimiter_keys_do_not_collide():
    store = InMemoryKVStorage()
    await store.set("b:c", "one", namespace="a")
    await store.set("c", "two", namespace="a:b")
    await store.set("a:b:c", "three")
    assert await store.get("b:c", "a") == "one"
    assert await store.get("c", "a:b") == "two"
    assert await store.get("a:b:c") == "three"
    assert await store.list_keys(namespace="a") == ["b:c"]
    assert await store.list_keys(namespace="a:b") == ["c"]
    assert await store.list_keys() == ["a:b:c"]
    await store.clear("a")
    assert await store.get("b:c", "a") is None
    assert await store.get("c", "a:b") == "two"
    assert await store.get("a:b:c") == "three"


@pytest.mark.asyncio
async def test_unnamespaced_and_empty_scope_and_clear_all():
    store = InMemoryKVStorage()
    await store.set("key", 1, "")
    await store.set("key", 2, "tenant")
    assert await store.get("key", None) == 1
    assert await store.list_keys(namespace="") == ["key"]
    await store.clear("")
    assert await store.get("key") is None
    assert await store.get("key", "tenant") == 2
    await store.clear(None)
    assert await store.get("key", "tenant") is None


@pytest.mark.asyncio
async def test_health_does_not_destroy_caller_probe_key_and_none_exists():
    store = InMemoryKVStorage()
    await store.set("__health_probe__", "keep")
    await store.set("none", None)
    await store.health_check()
    assert await store.get("__health_probe__") == "keep"
    assert await store.exists("none") is True
    assert (
        await store.get("none") is None
    )  # get alone cannot distinguish a missing value
