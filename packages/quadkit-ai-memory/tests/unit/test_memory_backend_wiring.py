"""A configured memory backend must not silently become process-local memory."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from quadkit import Application
from quadkit.ai.memory import MemoryModule
from quadkit.ai.memory.backends.in_memory import InMemoryMemoryBackend
from quadkit.ai.memory.config import MemoryConfig
from quadkit.ai.memory.di.provider import MemoryProvider
from quadkit.ai.memory.retrieval.retriever import MemoryRetriever
from quadkit.contracts.ai.memory import (
    EpisodicMemoryProtocol,
    MemoryEntry,
    MemoryQuery,
    MemoryStoreProtocol,
)
from quadkit.contracts.core.health import HealthCheckResult, HealthStatus
from quadkit.di.module import Module, module


class FalseyStore(InMemoryMemoryBackend):
    def __bool__(self):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["vector", "cache", "database", "typo"])
async def test_unsupported_selection_fails_before_any_registration(name):
    provider = MemoryProvider(config=MemoryConfig(default_backend=name))
    container = MagicMock()
    with pytest.raises(ValueError, match="backend"):
        await provider.register(container)
    container.singleton.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["database", "custom"])
async def test_real_application_refuses_unsupported_config(name):
    @module(imports=[MemoryModule.configure(MemoryConfig(default_backend=name))])
    class Host(Module):
        pass

    with pytest.raises(ValueError, match="backend"):
        async with Application.boot(modules=[Host]):
            pytest.fail("application started with an unrequested in-memory store")


@pytest.mark.asyncio
async def test_real_application_uses_exact_falsey_custom_store_everywhere():
    store = FalseyStore()

    @module(
        imports=[
            MemoryModule.configure(
                MemoryConfig(default_backend="custom"),
                enable_consolidation=False,
                store=store,
            )
        ]
    )
    class Host(Module):
        pass

    entry = MemoryEntry(
        id="one",
        owner_id="alice",
        content="memory",
        role="user",
        timestamp=datetime.now(UTC),
    )
    async with Application.boot(modules=[Host]) as app:
        resolved = await app.container.resolve(MemoryStoreProtocol)
        episodic = await app.container.resolve(EpisodicMemoryProtocol)
        retriever = await app.container.resolve(MemoryRetriever)
        assert resolved is store
        await episodic.record(entry)
        assert await store.get_recent(1, "alice") == [entry]
        found = await retriever.retrieve(MemoryQuery(owner_id="alice", query="memory"))
        assert [result.entry for result in found] == [entry]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "store"),
    [
        ("custom", None),
        ("custom", object()),
        ("in_memory", object()),
        ("vector", object()),
    ],
)
async def test_inconsistent_or_invalid_explicit_store_fails_without_registration(
    name, store
):
    provider = MemoryProvider(config=MemoryConfig(default_backend=name), store=store)
    container = MagicMock()
    with pytest.raises(ValueError, match=r"backend|store"):
        await provider.register(container)
    container.singleton.assert_not_called()


@pytest.mark.asyncio
async def test_custom_backend_health_propagates_status_without_details():
    store = FalseyStore()

    async def health_check(timeout=5.0):
        return HealthCheckResult(
            component="custom", status=HealthStatus.UNHEALTHY, error="secret detail"
        )

    store.health_check = health_check
    provider = MemoryProvider(
        config=MemoryConfig(default_backend="custom"), store=store
    )
    await provider.register(MagicMock())
    health = await provider.health_check()
    assert health.status == HealthStatus.UNHEALTHY
    assert "secret detail" not in str(health)


@pytest.mark.asyncio
async def test_injected_config_is_checked_and_disabled_config_does_not_boot_store():
    provider = MemoryProvider()
    provider.config = MemoryConfig(default_backend="vector")
    container = MagicMock()
    with pytest.raises(ValueError, match="backend"):
        await provider.register(container)
    container.singleton.assert_not_called()
    provider.config = MemoryConfig(enabled=False, default_backend="vector")
    await provider.register(container)
    assert container.singleton.call_count == 1
    assert (await provider.health_check()).status == HealthStatus.UNKNOWN


@pytest.mark.asyncio
async def test_health_failure_timeout_cancellation_and_shutdown():
    import asyncio
    from unittest.mock import AsyncMock

    store = FalseyStore()
    provider = MemoryProvider(
        config=MemoryConfig(default_backend="custom"), store=store
    )
    assert (await provider.health_check()).status == HealthStatus.UNKNOWN
    await provider.register(MagicMock())
    store.health_check = AsyncMock(side_effect=RuntimeError("secret"))
    result = await provider.health_check()
    assert result.status == HealthStatus.UNHEALTHY
    assert "secret" not in str(result)
    store.health_check = AsyncMock(return_value=object())
    assert (await provider.health_check()).status == HealthStatus.UNHEALTHY

    async def blocked(timeout):
        await asyncio.Event().wait()

    store.health_check = blocked
    assert (await provider.health_check(timeout=0.01)).status == HealthStatus.UNHEALTHY
    store.health_check = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await provider.health_check()
    await provider.shutdown()
    assert (await provider.health_check()).status == HealthStatus.UNKNOWN


@pytest.mark.asyncio
async def test_scheduler_keeps_selected_store_even_if_later_binding_differs():
    from unittest.mock import AsyncMock

    store = FalseyStore()
    provider = MemoryProvider(
        config=MemoryConfig(default_backend="custom"), store=store
    )
    await provider.register(MagicMock())
    container = MagicMock()
    container.resolve_optional = AsyncMock(return_value=object())
    try:
        await provider.boot(container)
        assert provider._scheduler is not None
        assert provider._scheduler._store is store
    finally:
        await provider.shutdown()
