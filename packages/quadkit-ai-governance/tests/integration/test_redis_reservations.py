"""Adversarial tests against a real single Redis server."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.ai.governance.resource.redis_reservations import (
    RedisReservation,
    RedisReservationLedger,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def redis_client():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    yield client
    await client.aclose()


@pytest.fixture
async def ledger(redis_client):
    instance = RedisReservationLedger(redis_client, uuid4().hex, uuid4(), 10)
    assert await instance.initialize()
    yield instance
    await redis_client.delete(instance._key)


async def test_concurrent_admission_capacity_and_release(ledger):
    async def attempt():
        return await ledger.try_acquire(uuid4(), 1, lease_ms=10000)

    results = await asyncio.gather(*(attempt() for _ in range(100)))
    winners = [item for item in results if item is not None]
    assert len(winners) == 10
    usage = await ledger.usage()
    assert (usage.used, usage.active, usage.capacity) == (10, 10, 10)
    assert sum(await asyncio.gather(*(ledger.release(item) for item in winners))) == 10
    assert (await ledger.usage()).used == 0


async def test_receipt_renewal_fences_stale_receipts_and_expiry(ledger):
    receipt = await ledger.try_acquire(uuid4(), 5, lease_ms=1000)
    assert receipt is not None
    renewed = await ledger.renew(receipt, lease_ms=1000)
    assert renewed is not None
    assert renewed.deadline_ms > receipt.deadline_ms
    assert not await ledger.release(receipt)
    assert await ledger.renew(receipt, lease_ms=1000) is None
    assert await ledger.inspect(receipt.receipt_id) == renewed
    assert await ledger.release(renewed)
    expiring = await ledger.try_acquire(uuid4(), 10, lease_ms=10)
    assert expiring is not None
    await asyncio.sleep(0.05)
    assert await ledger.inspect(expiring.receipt_id) is None
    assert not await ledger.release(expiring)
    assert await ledger.try_acquire(uuid4(), 10, lease_ms=1000) is not None


async def test_mismatched_identity_missing_ledger_and_corrupt_state_fail_closed(
    redis_client, ledger
):
    other = RedisReservationLedger(redis_client, "different", uuid4(), 10)
    other._key = ledger._key
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await other.initialize()
    receipt_id = uuid4()
    await redis_client.hset(ledger._key, "lease:" + str(receipt_id), "bad")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.try_acquire(uuid4(), 1, lease_ms=1000)
    assert await redis_client.hget(ledger._key, "lease:" + str(receipt_id)) == b"bad"
    await redis_client.delete(ledger._key)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.usage()


async def test_lost_reply_and_swallowed_cancellation_are_reconcilable(
    redis_client, ledger
):
    class Lost:
        async def eval(self, *args):
            await redis_client.eval(*args)
            raise OSError("secret redis details")

    original = ledger._client
    ledger._client = Lost()
    receipt_id = uuid4()
    with pytest.raises(RuntimeError, match="outcome unknown") as exc:
        await ledger.try_acquire(receipt_id, 3, lease_ms=10000)
    assert "secret" not in str(exc.value)
    ledger._client = original
    receipt = await ledger.inspect(receipt_id)
    assert receipt is not None
    assert receipt.amount == 3
    assert await ledger.release(receipt)

    entered = asyncio.Event()

    class Swallow:
        async def eval(self, *args):
            result = await redis_client.eval(*args)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return result

    ledger._client = Swallow()
    receipt_id = uuid4()
    task = asyncio.create_task(ledger.try_acquire(receipt_id, 2, lease_ms=10000))
    await asyncio.wait_for(entered.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ledger._client = original
    receipt = await ledger.inspect(receipt_id)
    assert receipt is not None
    assert receipt.amount == 2
    assert await ledger.release(receipt)


async def test_replay_and_wrong_receipt_do_not_modify_live_reservation(ledger):
    token = uuid4()
    receipt = await ledger.try_acquire(token, 3, lease_ms=10000)
    assert receipt is not None
    with pytest.raises(RuntimeError, match="already active"):
        await ledger.try_acquire(token, 3, lease_ms=10000)
    wrong = RedisReservation(
        receipt.ledger_id, receipt.receipt_id, 4, receipt.deadline_ms
    )
    assert not await ledger.release(wrong)
    assert await ledger.inspect(token) == receipt
    assert await ledger.release(receipt)


async def test_capacity_and_ledger_identity_must_match(redis_client):
    namespace = uuid4().hex
    identifier = uuid4()
    first = RedisReservationLedger(redis_client, namespace, identifier, 10)
    mismatch = RedisReservationLedger(redis_client, namespace, identifier, 11)
    other = RedisReservationLedger(redis_client, namespace, uuid4(), 10)
    try:
        assert await first.initialize()
        assert not await first.initialize()
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await mismatch.initialize()
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await other.initialize()
        assert await first.try_acquire(uuid4(), 10, lease_ms=1000) is not None
        assert await first.try_acquire(uuid4(), 1, lease_ms=1000) is None
    finally:
        await redis_client.delete(first._key)


async def test_ledger_with_ttl_is_not_used_or_reinitialized(redis_client, ledger):
    receipt = await ledger.try_acquire(uuid4(), 2, lease_ms=10000)
    assert receipt is not None
    assert await redis_client.pexpire(ledger._key, 30000)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.try_acquire(uuid4(), 1, lease_ms=1000)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.initialize()
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.release(receipt)
    assert await redis_client.hlen(ledger._key) == 2
    await redis_client.persist(ledger._key)
    assert await ledger.release(receipt)


async def test_inventory_finds_active_receipts_after_lost_reply_without_mutation(
    redis_client, ledger
):
    class Lost:
        async def eval(self, *args):
            await redis_client.eval(*args)
            raise OSError("lost receipt")

    normal = ledger._client
    ledger._client = Lost()
    expected = uuid4()
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.try_acquire(expected, 3, lease_ms=10000)
    ledger._client = normal
    second = await ledger.try_acquire(uuid4(), 2, lease_ms=10000)
    assert second is not None
    before = await redis_client.hgetall(ledger._key)
    inventory = await ledger.list_active()
    assert [str(x.receipt_id) for x in inventory] == sorted(
        str(x.receipt_id) for x in inventory
    )
    assert {item.receipt_id for item in inventory} == {expected, second.receipt_id}
    assert sum(item.amount for item in inventory) == 5
    assert await redis_client.hgetall(ledger._key) == before
    for item in inventory:
        assert await ledger.release(item)
    assert await ledger.list_active() == []


async def test_inventory_accepts_decoded_redis_responses_and_ignores_expired(
    redis_client, ledger
):
    redis = pytest.importorskip("redis.asyncio")
    decoded = redis.from_url(
        os.environ["QUADKIT_TEST_REDIS_URL"], decode_responses=True
    )
    try:
        receipt = await ledger.try_acquire(uuid4(), 1, lease_ms=10000)
        expired_id = uuid4()
        await redis_client.hset(ledger._key, f"lease:{expired_id}", "1:1")
        ledger._client = decoded
        assert await ledger.list_active() == [receipt]
        assert await redis_client.hexists(ledger._key, f"lease:{expired_id}")
    finally:
        ledger._client = redis_client
        await decoded.aclose()


async def test_inventory_is_bounded_and_validates_all_entries(redis_client):
    ledger = RedisReservationLedger(redis_client, uuid4().hex, uuid4(), 1024)
    try:
        await ledger.initialize()
        seconds, _ = await redis_client.time()
        deadline = (seconds + 60) * 1000
        entries = {f"lease:{uuid4()}": f"1:{deadline}" for _ in range(1024)}
        await redis_client.hset(ledger._key, mapping=entries)
        inventory = await ledger.list_active()
        assert len(inventory) == 1024
        assert sum(item.amount for item in inventory) == 1024
        await redis_client.hset(ledger._key, f"lease:{uuid4()}", f"1:{deadline}")
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await ledger.list_active()
    finally:
        await redis_client.delete(ledger._key)


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [
        ("lease:------------------------------------", "1:1"),
        ("lease:00000000-0000-4000-0000-000000000000", "1:1"),
        ("lease:00000000-0000-1000-8000-000000000000", "1:1"),
        ("lease:00000000-0000-4000-8000-000000000000", "01:1"),
        ("lease:00000000-0000-4000-8000-000000000000", "1:001"),
        ("lease:00000000-0000-4000-8000-000000000000", "11:1"),
    ],
)
async def test_inventory_and_mutations_fail_closed_on_noncanonical_entry(
    redis_client, ledger, bad_field, bad_value
):
    await redis_client.hset(ledger._key, bad_field, bad_value)
    before = await redis_client.hgetall(ledger._key)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.list_active()
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await ledger.try_acquire(uuid4(), 1, lease_ms=1000)
    assert await redis_client.hgetall(ledger._key) == before


async def test_inventory_rejects_forged_replies(ledger):
    class Fake:
        async def eval(self, *args):
            return [2, 1, [[str(uuid4()), 1, 100]]]

    ledger._client = Fake()
    with pytest.raises(RuntimeError, match="Invalid reservation inventory"):
        await ledger.list_active()


async def test_existing_only_attach_never_recreates_or_prunes(ledger, redis_client):
    assert await ledger.initialize(create_if_missing=False) is False
    receipt = await ledger.try_acquire(uuid4(), 1, lease_ms=10)
    assert receipt is not None
    await asyncio.sleep(0.03)
    before = await redis_client.hgetall(ledger._key)
    assert await ledger.initialize(create_if_missing=False) is False
    assert await redis_client.hgetall(ledger._key) == before
    with pytest.raises(TypeError):
        await ledger.initialize(create_if_missing=1)
    await redis_client.delete(ledger._key)
    with pytest.raises(RuntimeError):
        await ledger.initialize(create_if_missing=False)
    assert await redis_client.exists(ledger._key) == 0


async def test_existing_only_attach_rejects_bad_contents_and_ttl(ledger, redis_client):
    await redis_client.hset(ledger._key, "unexpected", "bad")
    with pytest.raises(RuntimeError):
        await ledger.initialize(create_if_missing=False)
    assert await redis_client.hget(ledger._key, "unexpected") == b"bad"
    await redis_client.hdel(ledger._key, "unexpected")
    await redis_client.pexpire(ledger._key, 10000)
    with pytest.raises(RuntimeError):
        await ledger.initialize(create_if_missing=False)
    assert await redis_client.pttl(ledger._key) > 0
