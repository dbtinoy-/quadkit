"""Canonical task request identity and replay conflict checks."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from enum import Enum
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.exceptions import IdempotencyConflictError, IdempotencyStoreError
from quadkit.result import Ok
from quadkit.tasks.execution.manager import IdempotencyManager, IdempotentTaskManager


class _Store:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def acquire(self, key: str, ttl: int) -> bool:
        raise AssertionError("submission does not acquire claims yet")


class _Mode(str, Enum):
    FIRST = "first"


def test_keys_canonical_and_client_key_is_scoped_by_caller() -> None:
    manager = IdempotencyManager(_Store())
    one = manager.generate_key("private-task", {"a": 1, "b": [True, None]})
    two = manager.generate_key("private-task", {"b": [True, None], "a": 1})
    assert one == two
    assert one != manager.generate_key("other-task", {"a": 1, "b": [True, None]})
    assert one != manager.generate_key("private-task", {"a": 1.0, "b": [True, None]})
    client = manager.generate_key("private-task", {}, "private-client")
    assert client == manager.generate_key("different-task", {"x": 1}, "private-client")
    assert client != manager.generate_key("private-task", {}, "other-client")
    assert one != client
    assert len(one.removeprefix("idempotency:task:v2:")) == 64
    assert "private-task" not in one and "private-client" not in client
    assert manager.generate_key("task", {"mode": _Mode.FIRST}) == manager.generate_key(
        "task", {"mode": "first"}
    )


def test_key_deterministic_across_python_hash_seeds() -> None:
    code = (
        "from quadkit.tasks.execution.manager import IdempotencyManager; "
        "print(IdempotencyManager(None).generate_key('task', {'b': 2, 'a': [1, 3]}))"
    )
    outputs = []
    for seed in ("1", "999"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        outputs.append(
            subprocess.check_output([sys.executable, "-c", code], env=env, text=True)
        )
    assert outputs[0] == outputs[1]


@pytest.mark.asyncio
async def test_client_key_conflicts_with_different_params_or_task() -> None:
    store, queue = _Store(), AsyncMock()
    queue.enqueue.return_value = Ok("accepted")
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    result = await manager.submit_task("task", {"x": 1, "y": [2]}, "private-key")
    assert (
        await manager.submit_task("task", {"y": [2], "x": 1}, "private-key")
    ).task_id == result.task_id
    for task, params in [("task", {"x": 2}), ("other", {"x": 1, "y": [2]})]:
        with pytest.raises(IdempotencyConflictError) as error:
            await manager.submit_task(task, params, "private-key")
        assert "private-key" not in str(error.value)
    queue.enqueue.assert_awaited_once()
    record = next(iter(store.values.values()))
    assert "task_name" not in record and "params" not in record
    assert "private-key" not in repr(store.values)
    assert not manager._submission_locks


@pytest.mark.asyncio
async def test_params_snapshot_prevents_caller_and_queue_mutation() -> None:
    store, queue = _Store(), AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()
    seen: list[Any] = []

    async def enqueue(job: Any) -> Any:
        seen.append(job.kwargs["items"][:])
        job.kwargs["items"].append("queue-mutated")
        entered.set()
        await release.wait()
        return Ok("accepted")

    queue.enqueue.side_effect = enqueue
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    params = {"items": ["original"]}
    owner = asyncio.create_task(manager.submit_task("task", params, "key"))
    await asyncio.wait_for(entered.wait(), 2)
    params["items"].append("caller-mutated")
    release.set()
    await owner
    assert seen == [["original"]]
    assert (
        await manager.submit_task("task", {"items": ["original"]}, "key")
    ).task_id == "accepted"
    with pytest.raises(IdempotencyConflictError):
        await manager.submit_task("task", params, "key")
    queue.enqueue.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"x": float("nan")},
        {"x": float("inf")},
        {1: "x"},
        {"x": b"bytes"},
        {"x": (1, 2)},
        {"x": object()},
    ],
)
async def test_noncanonical_params_rejected_before_store_or_queue(params: Any) -> None:
    store, queue = AsyncMock(), AsyncMock()
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(ValueError):
        await manager.submit_task("task", params, "key")
    store.get.assert_not_awaited()
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_cyclic_and_deep_params_rejected_before_store() -> None:
    store, queue = AsyncMock(), AsyncMock()
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    deep: Any = 1
    for _ in range(66):
        deep = [deep]
    for value in (cyclic, deep):
        with pytest.raises(ValueError):
            await manager.submit_task("task", {"x": value}, "key")
    store.get.assert_not_awaited()
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task,key",
    [
        ("", "key"),
        (" ", "key"),
        ("x" * 1025, "key"),
        ("task", ""),
        ("task", "  "),
        ("task", "x" * 513),
    ],
)
async def test_invalid_task_or_client_key_rejected_before_store(
    task: str, key: str
) -> None:
    store, queue = AsyncMock(), AsyncMock()
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(ValueError):
        await manager.submit_task(task, {}, key)
    store.get.assert_not_awaited()
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_or_malformed_fingerprint_records_fail_closed() -> None:
    store = _Store()
    manager = IdempotencyManager(store)
    key = manager.generate_key("task", {}, "key")
    store.values[key] = {
        "task_id": "old",
        "idempotency_key": key,
        "status": "submitted",
        "created_at": "2025-01-01",
    }
    with pytest.raises(IdempotencyStoreError, match="Invalid idempotency record"):
        await manager.check_duplicate(key, task_name="task", params={})
    await manager.record_submission(key, "new", "task", {})
    store.values[key]["fingerprint"] = "x" * 64
    with pytest.raises(IdempotencyStoreError, match="Invalid idempotency record"):
        await manager.check_duplicate(key)


@pytest.mark.asyncio
async def test_incomplete_match_input_rejected_before_store() -> None:
    store = AsyncMock()
    manager = IdempotencyManager(store)
    with pytest.raises(ValueError, match="together"):
        await manager.check_duplicate("key", task_name="task")
    with pytest.raises(ValueError, match="together"):
        await manager.check_duplicate("key", params={})
    store.get.assert_not_awaited()
