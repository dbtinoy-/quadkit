"""Receipt lease queue against a real Redis primary."""

# ruff: noqa: D103

import asyncio
import os
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

redis = pytest.importorskip("redis.asyncio")
from quadkit.tasks.backends import _redis_lease_scripts as scripts
from quadkit.tasks.backends.redis_lease import RedisLeaseQueue

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def queue():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    client = redis.from_url(url)
    queue = RedisLeaseQueue(client, f"test-{uuid4().hex}", uuid4())
    try:
        assert await queue.initialize() is True
        yield queue, client
    finally:
        await client.delete(*queue._keys)
        await client.aclose()


async def test_priority_duplicate_concurrency_and_release(queue):
    q, _ = queue
    assert await q.initialize() is False
    assert (
        sum(
            await asyncio.gather(
                *(q.enqueue("same", {"i": i}, priority=10) for i in range(20))
            )
        )
        == 1
    )
    assert await q.enqueue("other", {"x": 1}, priority=10)
    assert await q.enqueue("low", {}, priority=1)
    first = await q.claim(lease_ms=5000)
    assert first.task_id == "same"
    first.payload["i"] = -1
    assert not await q.enqueue("same", {})
    assert await q.release(first.task_id, first.receipt)
    assert not await q.ack(first.task_id, first.receipt)
    a = await q.claim(lease_ms=5000)
    b = await q.claim(lease_ms=5000)
    c = await q.claim(lease_ms=5000)
    assert [a.task_id, b.task_id, c.task_id] == ["other", "same", "low"]
    assert b.payload["i"] != -1
    assert b.receipt != first.receipt
    assert not await q.ack(b.task_id, first.receipt)
    assert all(await asyncio.gather(*(q.ack(x.task_id, x.receipt) for x in (a, b, c))))
    assert await q.claim(lease_ms=1000) is None


async def test_expiry_redelivery_old_receipts_cannot_settle_or_renew(queue):
    q, _ = queue
    await q.enqueue("id", {"v": [1]})
    old = await q.claim(lease_ms=20)
    await asyncio.sleep(0.05)
    assert not await q.ack(old.task_id, old.receipt)
    assert await q.renew(old.task_id, old.receipt, lease_ms=1000) is None
    deliveries = await asyncio.gather(*(q.claim(lease_ms=2000) for _ in range(16)))
    recovered = [d for d in deliveries if d is not None]
    assert len(recovered) == 1
    fresh = recovered[0]
    assert fresh.receipt != old.receipt
    assert fresh.payload == {"v": [1]}
    assert not await q.release(old.task_id, old.receipt)
    assert not await q.ack(old.task_id, old.receipt)
    assert await q.ack(fresh.task_id, fresh.receipt)
    # Reuse the ID; an old receipt must not settle a new incarnation.
    await q.enqueue("id", {"v": 2})
    newest = await q.claim(lease_ms=1000)
    assert not await q.ack("id", fresh.receipt)
    assert await q.ack("id", newest.receipt)


async def test_renew_and_expired_delivery_precedes_pending(queue):
    q, _ = queue
    await q.enqueue("a", {})
    delivery = await q.claim(lease_ms=200)
    new_deadline = await q.renew("a", delivery.receipt, lease_ms=1000)
    assert new_deadline > delivery.deadline_ms
    await q.enqueue("b", {})
    assert (await q.claim(lease_ms=1000)).task_id == "b"
    assert await q.renew("a", delivery.receipt, lease_ms=1)
    await asyncio.sleep(0.02)
    await q.enqueue("urgent", {}, priority=255)
    redelivered = await q.claim(lease_ms=1000)
    assert redelivered.task_id == "a"
    assert await q.ack("a", redelivered.receipt)


async def test_identity_expiry_corruption_and_sequence_fail_closed(queue):
    q, client = queue
    other = RedisLeaseQueue(
        client, q._keys[0].split("quadkit-lease:")[1].split("}")[0], uuid4()
    )
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await other.enqueue("x", {})
    await client.expire(q._keys[6], 10)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.enqueue("x", {})
    await client.persist(q._keys[6])
    await client.set(q._keys[5], "999999999999")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.enqueue("x", {})
    assert await client.hlen(q._keys[1]) == 0
    await client.delete(q._keys[5])
    await q.enqueue("x", {"secret": "value"})
    await client.hdel(q._keys[1], "x")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.claim(lease_ms=1000)
    assert await client.zscore(q._keys[0], "x") is not None
    await client.delete(q._keys[6])
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.claim(lease_ms=1000)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.initialize()


async def test_lost_and_cancelled_claim_can_be_recovered(queue):
    q, client = queue
    await q.enqueue("lost", {})
    eval_ = client.eval

    async def lost(*args):
        await eval_(*args)
        raise OSError("private")

    client.eval = lost
    with pytest.raises(RuntimeError, match="outcome unknown") as exc:
        await q.claim(lease_ms=20)
    assert "private" not in str(exc.value)
    client.eval = eval_
    await asyncio.sleep(0.05)
    delivery = await q.claim(lease_ms=1000)
    assert delivery.task_id == "lost"
    assert await q.ack(delivery.task_id, delivery.receipt)
    await q.enqueue("cancelled", {})
    written = asyncio.Event()

    async def paused(*args):
        result = await eval_(*args)
        written.set()
        await asyncio.Event().wait()
        return result

    client.eval = paused
    task = asyncio.create_task(q.claim(lease_ms=20))
    await asyncio.wait_for(written.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.eval = eval_
    await asyncio.sleep(0.05)
    delivery = await q.claim(lease_ms=1000)
    assert delivery.task_id == "cancelled"
    assert await q.ack(delivery.task_id, delivery.receipt)


async def test_competing_settlements_and_ambiguous_ack(queue):
    q, client = queue
    await q.enqueue("x", {})
    delivery = await q.claim(lease_ms=5000)
    outcomes = await asyncio.gather(
        q.release("x", delivery.receipt), q.ack("x", delivery.receipt)
    )
    assert sum(outcomes) == 1
    if outcomes[0]:
        current = await q.claim(lease_ms=1000)
        assert current.task_id == "x"
        assert await q.ack("x", current.receipt)
    else:
        assert await q.claim(lease_ms=1000) is None
    await q.enqueue("y", {})
    current = await q.claim(lease_ms=1000)
    original = client.eval

    async def lost(*args):
        await original(*args)
        raise OSError("sensitive detail")

    client.eval = lost
    with pytest.raises(RuntimeError, match="outcome unknown") as error:
        await q.ack("y", current.receipt)
    assert "sensitive" not in str(error.value)
    client.eval = original
    assert not await q.ack("y", current.receipt)
    assert await q.claim(lease_ms=1000) is None


async def test_concurrent_claims_across_clients_are_unique(queue):
    q, _client = queue
    name = q._keys[0].split("quadkit-lease:")[1].split("}")[0]
    peer_client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    peer = RedisLeaseQueue(peer_client, name, UUID(q._identity.rsplit(":", 1)[1]))
    try:
        for i in range(20):
            assert await q.enqueue(str(i), {"n": i})
        deliveries = await asyncio.gather(
            *(worker.claim(lease_ms=5000) for worker in [q, peer] * 20)
        )
        found = [delivery for delivery in deliveries if delivery is not None]
        assert len(found) == 20
        assert len({delivery.task_id for delivery in found}) == 20
        assert len({delivery.receipt for delivery in found}) == 20
        assert all(
            await asyncio.gather(*(peer.ack(d.task_id, d.receipt) for d in found))
        )
    finally:
        await peer_client.aclose()


async def test_concurrent_fresh_initialization_and_wrong_types():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    client = redis.from_url(url, decode_responses=True)
    name, queue_id = f"init-{uuid4().hex}", uuid4()
    q1, q2 = (
        RedisLeaseQueue(client, name, queue_id),
        RedisLeaseQueue(client, name, queue_id),
    )
    try:
        assert sorted(await asyncio.gather(q1.initialize(), q2.initialize())) == [
            False,
            True,
        ]
        assert await q1.enqueue("one", {"x": "✓"})
        item = await q2.claim(lease_ms=1000)
        assert item.payload == {"x": "✓"}
        assert await q1.ack(item.task_id, item.receipt)
        await client.set(q1._keys[0], "wrong type")
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await q1.enqueue("two", {})
        assert await client.hlen(q1._keys[1]) == 0
    finally:
        await client.delete(*q1._keys)
        await client.aclose()


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4, 5, 6])
async def test_wrong_key_types_prevent_enqueue_before_mutation(queue, index):
    q, client = queue
    await client.delete(q._keys[index])
    if index in (5, 6):
        await client.hset(q._keys[index], "corrupt", "1")
    else:
        await client.set(q._keys[index], "corrupt")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.enqueue("item", {})
    if index != 1:
        assert await client.exists(q._keys[1]) == 0
    if index != 0:
        assert await client.exists(q._keys[0]) == 0


async def test_corrupt_json_claim_is_unknown_and_repeats_after_expiry(queue):
    q, client = queue
    await q.enqueue("item", {})
    await client.hset(q._keys[1], "item", '{"secret":"private","x":NaN}')
    with pytest.raises(RuntimeError, match="delivery; outcome unknown") as error:
        await q.claim(lease_ms=10)
    assert "private" not in str(error.value)
    await asyncio.sleep(0.03)
    with pytest.raises(RuntimeError, match="delivery; outcome unknown"):
        await q.claim(lease_ms=1000)
    assert await client.zscore(q._keys[3], "item") is not None


async def test_missing_sequence_with_active_work_refuses_new_ordering(queue):
    q, client = queue
    await q.enqueue("a", {})
    delivery = await q.claim(lease_ms=5000)
    await client.delete(q._keys[5])
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.enqueue("b", {})
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.release("a", delivery.receipt)
    assert await client.zcard(q._keys[0]) == 0
    assert await q.ack("a", delivery.receipt)


async def test_inspect_pending_inflight_expired_reclaimed_and_absent(queue):
    q, _ = queue
    assert await q.inspect("id") is None
    await q.enqueue("id", {"nested": [1]}, priority=42)
    pending = await q.inspect("id")
    assert pending.state == "pending"
    assert pending.priority == 42
    assert pending.deadline_ms is None
    pending.payload["nested"].append(2)
    assert (await q.inspect("id")).payload == {"nested": [1]}
    first = await q.claim(lease_ms=100)
    active = await q.inspect("id")
    assert active.state == "in_flight"
    assert active.deadline_ms == first.deadline_ms
    await asyncio.sleep(0.14)
    expired = await q.inspect("id")
    assert expired.state == "expired"
    assert expired.deadline_ms == first.deadline_ms
    second = await q.claim(lease_ms=1000)
    assert second.receipt != first.receipt
    assert (await q.inspect("id")).state == "in_flight"
    assert await q.release("id", second.receipt)
    assert (await q.inspect("id")).state == "pending"
    third = await q.claim(lease_ms=1000)
    assert await q.ack("id", third.receipt)
    assert await q.inspect("id") is None


@pytest.mark.parametrize(
    "corrupt",
    [
        "payload",
        "receipt",
        "deadline",
        "priority",
        "sequence",
        "both",
        "score",
        "json",
        "ttl",
    ],
)
async def test_inspect_rejects_corrupt_observed_item(queue, corrupt):
    q, client = queue
    await q.enqueue("id", {"private": "secret"}, priority=2)
    if corrupt in {"receipt", "deadline", "both"}:
        await q.claim(lease_ms=10000)
    if corrupt == "payload":
        await client.hdel(q._keys[1], "id")
    elif corrupt == "receipt":
        await client.hset(q._keys[2], "id", "secret")
    elif corrupt == "deadline":
        await client.zrem(q._keys[3], "id")
    elif corrupt == "priority":
        await client.hset(q._keys[4], "id", "999")
    elif corrupt == "sequence":
        await client.delete(q._keys[5])
    elif corrupt == "both":
        await client.zadd(q._keys[0], {"id": 1})
    elif corrupt == "score":
        await client.zadd(q._keys[0], {"id": 0.5})
    elif corrupt == "json":
        await client.hset(q._keys[1], "id", '{"private": NaN}')
    elif corrupt == "ttl":
        await client.expire(q._keys[1], 100)
    with pytest.raises(RuntimeError) as error:
        await q.inspect("id")
    assert "secret" not in str(error.value)
    assert "private" not in str(error.value)


async def test_inspection_after_lost_enqueue_reply_does_not_prove_effects(queue):
    q, _ = queue
    original = q._client.eval

    async def lost(script, *args):
        result = await original(script, *args)
        if script == scripts.ENQUEUE:
            raise OSError("lost private response")
        return result

    q._client.eval = lost
    try:
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await q.enqueue("id", {"order": "42"}, priority=2)
        observed = await q.inspect("id")
        assert observed.state == "pending"
        assert observed.payload == {"order": "42"}
        assert observed.priority == 2
    finally:
        q._client.eval = original
    delivery = await q.claim(lease_ms=1000)
    assert await q.ack("id", delivery.receipt)
    assert await q.inspect("id") is None
    # Absence alone cannot distinguish a completed job from a never-enqueued ID.
    assert await q.inspect("never-enqueued") is None


async def test_inspection_competes_with_transitions_without_mutation(queue):
    q, _ = queue
    await q.enqueue("id", {"v": 1})

    async def observe():
        return await asyncio.gather(*(q.inspect("id") for _ in range(20)))

    snapshots, delivery = await asyncio.gather(observe(), q.claim(lease_ms=1000))
    assert all(item.state in ("pending", "in_flight") for item in snapshots)
    assert await q.ack("id", delivery.receipt)
    assert await q.inspect("id") is None


@pytest.mark.parametrize(
    "operation",
    ["initialize", "enqueue", "claim", "ack", "release", "renew", "inspect"],
)
@pytest.mark.parametrize("outcome", ["returns", "raises"])
async def test_swallowed_client_cancellation_does_not_report_success(
    queue, operation, outcome
):
    q, client = queue
    if operation not in ("enqueue", "initialize"):
        await q.enqueue("job", {"n": 1})
    delivery = (
        await q.claim(lease_ms=1000)
        if operation in ("ack", "release", "renew")
        else None
    )
    reached = asyncio.Event()
    original = client.eval

    async def swallow(*args):
        reply = await original(*args)
        reached.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if outcome == "raises":
                raise OSError("private late error") from None
            return reply

    client.eval = swallow
    if operation == "initialize":
        call = q.initialize()
    elif operation == "enqueue":
        call = q.enqueue("job", {"n": 1})
    elif operation == "claim":
        call = q.claim(lease_ms=1000)
    elif operation == "ack":
        call = q.ack("job", delivery.receipt)
    elif operation == "release":
        call = q.release("job", delivery.receipt)
    elif operation == "renew":
        call = q.renew("job", delivery.receipt, lease_ms=1000)
    else:
        call = q.inspect("job")
    running = asyncio.create_task(call)
    await asyncio.wait_for(reached.wait(), 2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    client.eval = original
    state = await q.inspect("job")
    if operation in ("ack", "initialize"):
        assert state is None
    else:
        assert state is not None
        assert state.state == (
            "in_flight" if operation in ("claim", "renew") else "pending"
        )


async def test_existing_only_attach_never_recreates_missing_queue(queue):
    q, client = queue
    assert await q.initialize(create_if_missing=False) is False
    await q.enqueue("job", {"x": 1})
    before = [await client.dump(key) for key in q._keys]
    assert await q.initialize(create_if_missing=False) is False
    assert [await client.dump(key) for key in q._keys] == before
    with pytest.raises(TypeError):
        await q.initialize(create_if_missing=1)
    await client.delete(q._keys[5])
    with pytest.raises(RuntimeError):
        await q.initialize(create_if_missing=False)
    assert await client.get(q._keys[5]) is None
    await client.delete(*q._keys)
    with pytest.raises(RuntimeError):
        await q.initialize(create_if_missing=False)
    assert not any(await asyncio.gather(*(client.exists(k) for k in q._keys)))


async def test_existing_only_attach_rejects_wrong_identity_and_ttl(queue):
    q, client = queue
    await client.set(q._keys[6], "wrong")
    with pytest.raises(RuntimeError):
        await q.initialize(create_if_missing=False)
    await client.set(q._keys[6], q._identity, px=10000)
    with pytest.raises(RuntimeError):
        await q.initialize(create_if_missing=False)
    assert await client.pttl(q._keys[6]) > 0
