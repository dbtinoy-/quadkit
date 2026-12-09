"""Configuration and registry wiring for the experimental Redis lease queue."""

from __future__ import annotations

from pathlib import Path

import pytest

from quadkit.contracts.core.config import Environment
from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.di import Container
from quadkit.tasks import TasksModule
from quadkit.tasks.config import NamedTaskConfig, TaskBackendConfig, TaskConfig


def test_named_config_preserves_lease() -> None:
    """Named backend materialization retains the operator's lease duration."""
    entry = NamedTaskConfig(
        name="jobs", type="redis_leased", redis_lease_seconds=42.5, queue_name="q"
    )
    config = TaskConfig.from_named(entry)
    assert config.backend.type == "redis_leased"
    assert config.backend.queue_name == "q"
    assert config.backend.redis_lease_seconds == 42.5


@pytest.mark.parametrize("lease", [0, 0.049, -1, 86401, float("inf"), float("nan")])
@pytest.mark.parametrize("named", [False, True])
def test_invalid_lease_config_is_rejected(lease: float, named: bool) -> None:
    """Out-of-range lease durations fail config validation."""
    factory = (
        (lambda: NamedTaskConfig(name="jobs", redis_lease_seconds=lease))
        if named
        else (lambda: TaskBackendConfig(redis_lease_seconds=lease))
    )
    with pytest.raises(ValueError, match="redis_lease_seconds"):
        factory()


def test_nonfinite_lease_rejected_at_backend_construction() -> None:
    """Direct construction also rejects nonfinite durations."""
    pytest.importorskip("redis")
    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue

    with pytest.raises(ValueError, match="lease_seconds"):
        RedisLeasedTaskQueue(lease_seconds=float("nan"))


def test_production_validation_checks_leased_redis_url() -> None:
    """Leased Redis does not bypass the standard production placeholder check."""
    config = TaskConfig(backend=TaskBackendConfig(type="redis_leased"))
    issues = config.validate_for_environment(Environment.PRODUCTION)
    assert [issue.field for issue in issues] == ["backend.redis_url"]


def test_production_validation_checks_named_leased_redis() -> None:
    """Missing and placeholder URLs on named leased queues are reported."""
    config = TaskConfig(
        backends=[
            NamedTaskConfig(name="first", type="redis_leased"),
            NamedTaskConfig(
                name="second", type="redis_leased", redis_url="redis://localhost:6379"
            ),
            NamedTaskConfig(
                name="valid",
                type="redis_leased",
                redis_url="redis://secure.example:6379",
            ),
        ]
    )
    issues = config.validate_for_environment(Environment.PRODUCTION)
    assert [issue.field for issue in issues] == [
        "backends[0].redis_url",
        "backends[1].redis_url",
    ]


def test_yaml_and_environment_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YAML selects the leased backend, while environment can override its lease."""
    path = tmp_path / "application.yaml"
    path.write_text(
        "tasks:\n  backend:\n    type: redis_leased\n    queue_name: yaml-jobs\n"
        "    redis_lease_seconds: 10\n  worker:\n    worker_count: 0\n"
        "  scheduler:\n    enabled: false\n"
    )
    monkeypatch.setenv("QK_TASKS__BACKEND__REDIS_LEASE_SECONDS", "42.5")
    config = TaskConfig.from_yaml(path)
    assert config.backend.type == "redis_leased"
    assert config.backend.queue_name == "yaml-jobs"
    assert config.backend.redis_lease_seconds == 42.5
    assert config.worker.worker_count == 0
    assert config.scheduler.enabled is False


@pytest.mark.asyncio
async def test_late_config_wires_leased_queue_into_real_container() -> None:
    """A producer-only module resolves the configured backend and role."""
    pytest.importorskip("redis")
    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue

    module = TasksModule.configure()
    provider = module.providers[0]
    provider.config = TaskConfig.from_dict(
        {
            "backend": {
                "type": "redis_leased",
                "queue_name": "test",
                "redis_lease_seconds": 8,
            },
            "worker": {"worker_count": 0},
            "scheduler": {"enabled": False},
        }
    )
    container = Container()
    await provider.register(container)
    queue = await container.resolve(TaskQueueProtocol)
    assert isinstance(queue, RedisLeasedTaskQueue)
    assert queue.lease_ms == 8000
    assert provider.worker_count == 0
    assert provider.enable_scheduler is False
    await provider.boot(container)
    try:
        assert provider.worker_pool is not None
        assert provider.worker_pool.workers == []
        assert provider.scheduler is None
    finally:
        await provider.shutdown()


@pytest.mark.asyncio
async def test_named_leased_queue_is_injected_with_its_lease() -> None:
    """Named DI binds the primary leased queue with the named duration."""
    pytest.importorskip("redis")
    from typing import Annotated

    from quadkit.di.markers import Named
    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue

    config = TaskConfig(
        backends=[
            NamedTaskConfig(
                name="shared",
                primary=True,
                type="redis_leased",
                queue_name="named",
                redis_lease_seconds=12.5,
            )
        ]
    )
    provider = TasksModule.configure(
        config=config, worker_count=0, enable_scheduler=False
    ).providers[0]
    container = Container()
    await provider.register(container)
    queue = await container.resolve(Annotated[TaskQueueProtocol, Named("shared")])
    assert isinstance(queue, RedisLeasedTaskQueue)
    assert queue.lease_ms == 12500
    assert queue is await container.resolve(TaskQueueProtocol)
    assert queue is provider.queue
    await provider.shutdown()


def test_missing_redis_extra_fails_when_backend_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registry construction stays lazy and emits an actionable missing-extra error."""
    from quadkit.tasks.backends import redis_leased
    from quadkit.tasks.backends.registry import TaskBackendRegistry

    monkeypatch.setattr(redis_leased, "redis", None)
    registry = TaskBackendRegistry.with_defaults()
    assert registry.create_backend(TaskConfig()).__class__.__name__ == "MemoryTaskQueue"
    with pytest.raises(ImportError, match=r"quadkit-tasks\[redis\]"):
        registry.create_backend(
            TaskConfig(backend=TaskBackendConfig(type="redis_leased"))
        )
