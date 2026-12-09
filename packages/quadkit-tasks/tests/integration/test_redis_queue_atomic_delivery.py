"""Atomic task queue transitions against a real standalone Redis server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from quadkit.tasks.backends.redis import RedisTaskQueue
from quadkit.tasks.exceptions import DuplicateTaskError
from quadkit.tasks.models.job import JobProtocol

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ResponseError = pytest.importorskip("redis.exceptions").ResponseError


@pytest_asyncio.fixture
async def queue() -> AsyncIterator[RedisTaskQueue]:
    """Use unique keys and remove them after each test."""
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    pytest.importorskip("redis.asyncio")
    queue = RedisTaskQueue(url, queue_name=f"qk-atomic-{uuid4().hex}")
    try:
        yield queue
    finally:
        await queue.clear()
        await queue.close()


async def test_concurrent_duplicate_enqueue_does_not_overwrite(
    queue: RedisTaskQueue,
) -> None:
    """Only one producer wins; later submissions cannot overwrite pending or active data."""
    jobs = [
        JobProtocol(id="same", name="work", kwargs={"producer": i}) for i in range(40)
    ]
    results = await asyncio.gather(*(queue.enqueue(job) for job in jobs))
    winners = [i for i, result in enumerate(results) if result.is_ok()]
    assert len(winners) == 1
    assert all(
        isinstance(result.unwrap_err(), DuplicateTaskError)
        for result in results
        if result.is_err()
    )
    job = await queue.dequeue()
    assert job is not None
    assert job.kwargs == {"producer": winners[0]}
    assert (await queue.enqueue(jobs[0])).is_err()
    await queue.nack("same")
    assert (await queue.enqueue(jobs[0])).is_err()
    retried = await queue.dequeue()
    assert retried is not None
    assert retried.kwargs == {"producer": winners[0]}
    await queue.ack("same")
    assert (await queue.enqueue(jobs[0])).is_ok()


async def test_priority_fifo_and_requeue_order(queue: RedisTaskQueue) -> None:
    """Priority dominates insertion order; requeued jobs go behind equal priority."""
    for id_, priority in [("low", 1), ("high-a", 20), ("high-b", 20)]:
        assert (
            await queue.enqueue(JobProtocol(id=id_, name="work", priority=priority))
        ).is_ok()
    first = await queue.dequeue()
    assert first is not None
    assert first.id == "high-a"
    await queue.nack(first.id)
    for expected in ("high-b", "high-a", "low"):
        job = await queue.dequeue()
        assert job is not None
        assert job.id == expected
        await queue.ack(job.id)
    assert await queue.dequeue() is None


async def test_concurrent_dequeues_do_not_duplicate_delivery(
    queue: RedisTaskQueue,
) -> None:
    """Each accepted job has exactly one in-flight entry after concurrent dequeue."""
    for i in range(30):
        assert (await queue.enqueue(JobProtocol(id=str(i), name="work"))).is_ok()
    deliveries = await asyncio.gather(*(queue.dequeue() for _ in range(60)))
    jobs = [job for job in deliveries if job is not None]
    assert len(jobs) == 30
    assert len({job.id for job in jobs}) == 30
    client = await queue._get_redis()
    assert await client.hlen(f"{queue.queue_name}:processing") == 30
    assert await client.hlen(f"{queue.queue_name}:tasks") == 0
    assert await client.zcard(queue.queue_name) == 0
    await asyncio.gather(*(queue.ack(job.id) for job in jobs))
    assert await client.hlen(f"{queue.queue_name}:processing") == 0


@pytest.mark.parametrize("key_suffix", ["", ":tasks", ":processing", ":seq"])
async def test_wrong_key_type_never_partially_accepts(
    queue: RedisTaskQueue, key_suffix: str
) -> None:
    """Preflight rejects corrupted key types before sequence or payload mutations."""
    client = await queue._get_redis()
    key = queue.queue_name + key_suffix
    if key_suffix == ":seq":
        await client.hset(key, "unexpected", "value")
    else:
        await client.set(key, "unexpected")
    with pytest.raises(ResponseError, match="Invalid task queue key type"):
        await queue.enqueue(JobProtocol(id="job", name="work"))
    for suffix in ("", ":tasks", ":processing", ":seq"):
        if suffix != key_suffix:
            assert await client.exists(queue.queue_name + suffix) == 0


async def test_corrupt_pending_entry_is_not_popped(queue: RedisTaskQueue) -> None:
    """Missing payload leaves the pending sorted-set member untouched for repair."""
    client = await queue._get_redis()
    await client.zadd(queue.queue_name, {"orphan": 1})
    with pytest.raises(ResponseError, match="Inconsistent task queue delivery"):
        await queue.dequeue()
    assert await client.zscore(queue.queue_name, "orphan") == 1
    assert await client.hlen(f"{queue.queue_name}:processing") == 0


async def test_invalid_payload_is_parked_in_processing(queue: RedisTaskQueue) -> None:
    """A non-decodable payload is not dropped after the atomic pending transition."""
    client = await queue._get_redis()
    await client.zadd(queue.queue_name, {"id": 1})
    await client.hset(f"{queue.queue_name}:tasks", "id", "not-json")
    with pytest.raises(ValueError, match=r"invalid literal|Expecting value"):
        await queue.dequeue()
    assert await client.hget(f"{queue.queue_name}:processing", "id") == b"not-json"
    assert await client.zscore(queue.queue_name, "id") is None


@pytest.mark.parametrize("sequence", ["999999999999", "broken", "-1"])
async def test_exhausted_or_invalid_sequence_fails_before_writes(
    queue: RedisTaskQueue, sequence: str
) -> None:
    """Sequence validation prevents silent priority inversion or partial insertion."""
    client = await queue._get_redis()
    await client.set(f"{queue.queue_name}:seq", sequence)
    with pytest.raises(ResponseError, match="Invalid or exhausted"):
        await queue.enqueue(JobProtocol(id="id", name="work"))
    assert await client.zcard(queue.queue_name) == 0
    assert await client.hlen(f"{queue.queue_name}:tasks") == 0
    assert await client.get(f"{queue.queue_name}:seq") == sequence.encode()


async def test_requeue_rejects_conflicting_pending_entry(queue: RedisTaskQueue) -> None:
    """Conflicting data cannot be overwritten while moving a processing job back."""
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    assert await queue.dequeue() is not None
    client = await queue._get_redis()
    await client.hset(f"{queue.queue_name}:tasks", "id", "other")
    with pytest.raises(ResponseError, match="Inconsistent task queue requeue"):
        await queue.nack("id")
    assert await client.hget(f"{queue.queue_name}:tasks", "id") == b"other"
    assert await client.hexists(f"{queue.queue_name}:processing", "id")
    assert await client.zcard(queue.queue_name) == 0


async def test_ack_requires_existing_delivery(queue: RedisTaskQueue) -> None:
    """An unknown ID cannot be presented to a worker as an acknowledged delivery."""
    with pytest.raises(RuntimeError, match="delivery missing"):
        await queue.ack("missing")
    with pytest.raises(RuntimeError, match="delivery missing"):
        await queue.nack("missing")


async def test_highest_priority_preserves_exact_fifo_score(
    queue: RedisTaskQueue,
) -> None:
    """Lua's score encoding preserves adjacent sequence values at priority 255."""
    for id_ in ("a", "b", "c"):
        assert (
            await queue.enqueue(JobProtocol(id=id_, name="work", priority=255))
        ).is_ok()
    client = await queue._get_redis()
    scores = [await client.zscore(queue.queue_name, id_) for id_ in ("a", "b", "c")]
    assert scores == [-254999999999999, -254999999999998, -254999999999997]
    for expected in ("a", "b", "c"):
        job = await queue.dequeue()
        assert job is not None
        assert job.id == expected
        await queue.ack(job.id)


async def test_abandoned_delivery_can_be_requeued_after_quiescence(
    queue: RedisTaskQueue,
) -> None:
    """A new client can explicitly recover processing after the old worker stops."""
    assert (await queue.enqueue(JobProtocol(id="abandoned", name="work"))).is_ok()
    assert await queue.dequeue() is not None
    recovery = RedisTaskQueue(queue.redis_url, queue_name=queue.queue_name)
    try:
        await recovery.nack("abandoned")
        recovered = await recovery.dequeue()
        assert recovered is not None
        assert recovered.id == "abandoned"
        await recovery.ack(recovered.id)
    finally:
        await recovery.close()


async def test_requeue_detects_processing_change_before_script(
    queue: RedisTaskQueue,
) -> None:
    """A concurrent change between read and requeue is not overwritten."""
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    assert await queue.dequeue() is not None
    client = await queue._get_redis()
    original_eval = client.eval

    async def competing_eval(*args: object) -> object:
        await client.hset(f"{queue.queue_name}:processing", "id", "replacement")
        return await original_eval(*args)

    client.eval = competing_eval
    try:
        with pytest.raises(ResponseError, match="changed or missing"):
            await queue.nack("id")
        assert (
            await client.hget(f"{queue.queue_name}:processing", "id") == b"replacement"
        )
        assert await client.zcard(queue.queue_name) == 0
        assert await client.hlen(f"{queue.queue_name}:tasks") == 0
    finally:
        client.eval = original_eval
