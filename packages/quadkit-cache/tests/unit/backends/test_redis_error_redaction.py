"""Redis errors must not expose cache keys or backend exception text."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest

import quadkit.cache.backends.redis.backend as backend_module
from quadkit.cache.backends.redis.backend import RedisCacheBackend
import quadkit.cache.backends.redis.resilient as resilient_module
from quadkit.cache.backends.redis.resilient import ResilientRedisCacheBackend
from quadkit.cache.config import CacheOperationConfig

SECRET_KEY = "secret-idempotency-key-012345"
SECRET_ERROR = "secret-redis-connection-password"


class FailingStore:
    async def get(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)

    async def set(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)

    async def get_many(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)

    async def set_if_absent(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)

    async def exists(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)

    async def delete(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)

    async def keys(self, *args: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)


class FailingBreaker:
    async def call(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET_ERROR)


OPERATIONS = [
    ("get", (SECRET_KEY,)),
    ("set", (SECRET_KEY, "value")),
    ("delete", (SECRET_KEY,)),
    ("exists", (SECRET_KEY,)),
    ("clear", ()),
    ("get_many", ([SECRET_KEY],)),
    ("set_many", ({SECRET_KEY: "value"},)),
    ("delete_many", ([SECRET_KEY],)),
    ("delete_pattern", (SECRET_KEY,)),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "args"), OPERATIONS)
async def test_redis_backend_failure_redacts_key_and_exception(
    monkeypatch: pytest.MonkeyPatch, operation: str, args: tuple[Any, ...]
) -> None:
    logger = Mock()
    monkeypatch.setattr(backend_module, "logger", logger)
    backend = RedisCacheBackend(
        store=FailingStore(), config=CacheOperationConfig(key_prefix="private")
    )
    result = await getattr(backend, operation)(*args)
    assert result.is_err()
    error = result.unwrap_err()
    assert SECRET_KEY not in repr(error.__dict__) + str(error)
    assert SECRET_ERROR not in repr(error.__dict__) + str(error)
    assert SECRET_KEY not in repr(logger.mock_calls)
    assert SECRET_ERROR not in repr(logger.mock_calls)
    assert "RuntimeError" in str(error)


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "args"), OPERATIONS)
async def test_resilient_backend_failure_redacts_key_and_exception(
    monkeypatch: pytest.MonkeyPatch, operation: str, args: tuple[Any, ...]
) -> None:
    logger = Mock()
    monkeypatch.setattr(resilient_module, "logger", logger)
    # The breaker raises before the inner implementation is called.
    backend = ResilientRedisCacheBackend(
        inner=RedisCacheBackend(FailingStore()), breaker=FailingBreaker()
    )
    result = await getattr(backend, operation)(*args)
    assert result.is_err()
    assert SECRET_ERROR not in str(result.unwrap_err())
    assert SECRET_KEY not in repr(logger.mock_calls)
    assert SECRET_ERROR not in repr(logger.mock_calls)
    assert "RuntimeError" in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_unsupported_pattern_delete_does_not_log_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(backend_module, "logger", logger)
    backend = RedisCacheBackend(
        store=object(), config=CacheOperationConfig(key_prefix="private")
    )
    result = await backend.delete_pattern(SECRET_KEY)
    assert result.is_err()
    assert logger.warning.called
    assert SECRET_KEY not in repr(logger.mock_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("resilient", [False, True])
async def test_atomic_failure_does_not_disclose_key_or_backend_error(
    monkeypatch: pytest.MonkeyPatch, resilient: bool
) -> None:
    logger = Mock()
    monkeypatch.setattr(backend_module, "logger", logger)
    monkeypatch.setattr(resilient_module, "logger", logger)
    inner = RedisCacheBackend(FailingStore())
    backend = (
        ResilientRedisCacheBackend(inner=inner, breaker=FailingBreaker())
        if resilient
        else inner
    )
    result = await backend.set_if_absent(SECRET_KEY, "value", ttl=60)
    assert result.is_err()
    assert SECRET_KEY not in str(result.unwrap_err()) + repr(logger.mock_calls)
    assert SECRET_ERROR not in str(result.unwrap_err()) + repr(logger.mock_calls)
