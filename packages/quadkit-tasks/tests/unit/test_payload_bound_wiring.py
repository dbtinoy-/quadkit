"""Payload-bound uniformity: every registry backend enforces the same bound.

Regression suite for the ``redis_leased`` payload-bound collision: the
experimental leased queue accepted unbounded payloads while the docs promised
("every backend refuses") and every sibling enforced
``worker.max_payload_bytes``. The bound is now a constructor parameter on all
five backends, threaded from config through the registry factories (and the
DI provider fallback + convenience factories).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.config import NamedTaskConfig, TaskBackendConfig, TaskConfig
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES
from quadkit.tasks.exceptions import TaskValidationError
from quadkit.tasks.models.job import JobProtocol


def _job(job_id: str = "job-1", blob_size: int = 0) -> JobProtocol:
    kwargs: dict[str, Any] = {"blob": "x" * blob_size} if blob_size else {}
    return JobProtocol(id=job_id, name="probe", kwargs=kwargs)


class TestRedisLeasedPayloadBound:
    """``RedisLeasedTaskQueue`` refuses oversized payloads like its siblings."""

    def _queue(self, **kwargs: Any) -> Any:
        pytest.importorskip("redis")
        from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue

        queue = RedisLeasedTaskQueue(**kwargs)
        queue._eval = AsyncMock(return_value=1)  # type: ignore[method-assign]
        return queue

    @pytest.mark.asyncio
    async def test_oversized_payload_is_refused_typed(self) -> None:
        """Oversized jobs fail with a typed TaskValidationError."""
        queue = self._queue()
        result = await queue.enqueue(_job("big", 2 * 1024 * 1024))
        assert not result.is_ok()
        assert type(result.unwrap_err()) is TaskValidationError

    @pytest.mark.asyncio
    async def test_refusal_happens_before_any_redis_call(self) -> None:
        """The refusal precedes any Redis round-trip."""
        queue = self._queue()
        await queue.enqueue(_job("big", 2 * 1024 * 1024))
        queue._eval.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_small_payload_still_enqueues(self) -> None:
        """Small jobs still enqueue exactly once."""
        queue = self._queue()
        result = await queue.enqueue(_job("small"))
        assert result.is_ok()
        assert result.unwrap() == "small"
        queue._eval.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_custom_bound_is_honored(self) -> None:
        """A constructor-supplied bound replaces the default."""
        queue = self._queue(max_payload_bytes=64)
        result = await queue.enqueue(_job("over", 1024))
        assert not result.is_ok()
        assert type(result.unwrap_err()) is TaskValidationError

    def test_default_bound_matches_constant(self) -> None:
        """The default bound is the shared constant."""
        queue = self._queue()
        assert queue.max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES

    def test_class_level_default_without_init(self) -> None:
        """Instances built without __init__ still carry the bound."""
        pytest.importorskip("redis")
        from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue

        assert (
            RedisLeasedTaskQueue.__new__(RedisLeasedTaskQueue).max_payload_bytes
            == DEFAULT_MAX_PAYLOAD_BYTES
        )


class TestBoundConstructorParams:
    """Every backend accepts the bound; defaults are unchanged."""

    def test_memory_param(self) -> None:
        """Memory queue accepts the bound parameter."""
        assert MemoryTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert MemoryTaskQueue(max_payload_bytes=8).max_payload_bytes == 8

    def test_redis_param(self) -> None:
        """Redis queue accepts the bound parameter."""
        pytest.importorskip("redis")
        from quadkit.tasks.backends.redis import RedisTaskQueue

        assert RedisTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert RedisTaskQueue(max_payload_bytes=8).max_payload_bytes == 8

    def test_rabbitmq_param(self) -> None:
        """RabbitMQ queue accepts the bound parameter."""
        pytest.importorskip("aio_pika")
        from quadkit.tasks.backends.rabbitmq import RabbitMQTaskQueue

        assert RabbitMQTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert RabbitMQTaskQueue(max_payload_bytes=8).max_payload_bytes == 8

    def test_postgres_param(self) -> None:
        """Postgres queue accepts the bound parameter."""
        from quadkit.tasks.backends.postgres import PostgresTaskQueue

        assert PostgresTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert PostgresTaskQueue(max_payload_bytes=8).max_payload_bytes == 8


class TestBoundFactoryThreading:
    """``worker.max_payload_bytes`` reaches every backend built by config."""

    def _config(self, backend_type: str, bound: int) -> TaskConfig:
        backend = TaskBackendConfig(type=backend_type)  # type: ignore[arg-type]
        if backend_type == "postgres":
            backend.postgres_dsn = "postgresql://localhost:5432/tasks"
        config = TaskConfig(backend=backend)
        config.worker.max_payload_bytes = bound
        return config

    def _create(self, backend_type: str, bound: int) -> Any:
        from quadkit.tasks.backends.registry import TaskBackendRegistry

        return TaskBackendRegistry.with_defaults().create_backend(
            self._config(backend_type, bound)
        )

    def test_memory_factory(self) -> None:
        """Registry threads the configured bound into memory."""
        assert self._create("memory", 1234).max_payload_bytes == 1234

    def test_redis_factory(self) -> None:
        """Registry threads the configured bound into redis."""
        pytest.importorskip("redis")
        assert self._create("redis", 1234).max_payload_bytes == 1234

    def test_redis_leased_factory(self) -> None:
        """Registry threads the configured bound into redis_leased."""
        pytest.importorskip("redis")
        assert self._create("redis_leased", 1234).max_payload_bytes == 1234

    def test_rabbitmq_factory(self) -> None:
        """Registry threads the configured bound into rabbitmq."""
        pytest.importorskip("aio_pika")
        assert self._create("rabbitmq", 1234).max_payload_bytes == 1234

    def test_postgres_factory(self) -> None:
        """Registry threads the configured bound into postgres."""
        assert self._create("postgres", 1234).max_payload_bytes == 1234

    def test_default_config_keeps_default_bound(self) -> None:
        """Default config keeps the default bound."""
        assert self._create("memory", DEFAULT_MAX_PAYLOAD_BYTES).max_payload_bytes == (
            DEFAULT_MAX_PAYLOAD_BYTES
        )


class TestBoundProviderAndFactories:
    """The DI provider fallback and convenience factories honor the bound."""

    def test_provider_fallback_uses_config_bound(self) -> None:
        """Provider fallback honors the configured bound."""
        from quadkit.tasks.di.provider import TaskProvider

        config = TaskConfig(backends=[NamedTaskConfig(name="a", type="memory")])
        config.worker.max_payload_bytes = 4321
        provider = TaskProvider(config=config)
        assert isinstance(provider.queue, MemoryTaskQueue)
        assert provider.queue.max_payload_bytes == 4321

    def test_provider_without_config_keeps_default(self) -> None:
        """Provider without config keeps the default bound."""
        from quadkit.tasks.di.provider import TaskProvider

        provider = TaskProvider()
        assert provider.queue.max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES

    def test_memory_factory_passthrough(self) -> None:
        """Memory convenience factory passes the bound through."""
        from quadkit.tasks.di.factories import create_memory_task_provider

        assert (
            create_memory_task_provider(max_payload_bytes=77).queue.max_payload_bytes
            == 77
        )
        assert (
            create_memory_task_provider().queue.max_payload_bytes
            == DEFAULT_MAX_PAYLOAD_BYTES
        )

    def test_redis_factory_passthrough(self) -> None:
        """Redis convenience factory passes the bound through."""
        pytest.importorskip("redis")
        from quadkit.tasks.di.factories import create_redis_task_provider

        assert (
            create_redis_task_provider(max_payload_bytes=77).queue.max_payload_bytes
            == 77
        )

    def test_rabbitmq_factory_passthrough(self) -> None:
        """RabbitMQ convenience factory passes the bound through."""
        pytest.importorskip("aio_pika")
        from quadkit.tasks.di.factories import create_rabbitmq_task_provider

        assert (
            create_rabbitmq_task_provider(max_payload_bytes=77).queue.max_payload_bytes
            == 77
        )
