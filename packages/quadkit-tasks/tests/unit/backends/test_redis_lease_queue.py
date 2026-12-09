"""Input, acknowledgement and unknown-outcome lease queue boundaries."""

# ruff: noqa: D103

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from quadkit.tasks.backends import _redis_lease_scripts as scripts
from quadkit.tasks.backends.redis_lease import RedisLeaseQueue

pytestmark = pytest.mark.asyncio


def queue(response=1):
    client = type("Client", (), {})()
    client.eval = AsyncMock(return_value=response)
    return RedisLeaseQueue(client, "tenant", uuid4()), client


@pytest.mark.parametrize("bad", ["", " ", "{tag}", "a" * 201, "\ud800"])
async def test_invalid_namespace(bad):
    with pytest.raises(ValueError, match="namespace"):
        RedisLeaseQueue(object(), bad, uuid4())


async def test_invalid_configuration():
    q, client = queue()
    with pytest.raises(ValueError, match="queue_id"):
        RedisLeaseQueue(client, "q", UUID(int=0))
    with pytest.raises(TypeError, match="eval"):
        RedisLeaseQueue(object(), "q", uuid4())
    with pytest.raises(ValueError, match="priority"):
        await q.enqueue("id", {}, priority=True)
    with pytest.raises(ValueError, match="lease_ms"):
        await q.claim(lease_ms=True)
    with pytest.raises(ValueError, match="lease_ms"):
        await q.claim(lease_ms=86_400_001)
    with pytest.raises(ValueError, match="receipt"):
        await q.ack("id", UUID(int=0))
    client.eval.assert_not_awaited()


@pytest.mark.parametrize(
    "payload",
    [
        {"x": float("nan")},
        {"x": (1, 2)},
        {1: "x"},
        {"x": b"bytes"},
        {"x": "x" * 1_048_577},
    ],
)
async def test_invalid_payload_does_not_call_redis(payload):
    q, client = queue()
    with pytest.raises(ValueError, match="payload"):
        await q.enqueue("id", payload)
    client.eval.assert_not_awaited()


@pytest.mark.parametrize("response", [None, True, "1", -1, 2, {}])
async def test_acknowledgements_are_exact(response):
    q, _ = queue(response)
    for call in (
        q.initialize,
        lambda: q.enqueue("id", {}),
        lambda: q.ack("id", uuid4()),
        lambda: q.release("id", uuid4()),
    ):
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await call()


@pytest.mark.parametrize("response", [True, -1, "3", None, []])
async def test_renew_rejects_invalid_response(response):
    q, _ = queue(response)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await q.renew("id", uuid4(), lease_ms=1000)


@pytest.mark.parametrize(
    "response",
    [
        [b"id", b"{}"],
        [b"", b"{}", 1],
        [b"id", b"[]", 1],
        [b"id", b'{"x":1,"x":2}', 1],
        [b"id", b"{}", True],
        [b"id", b"{}", 0],
    ],
)
async def test_invalid_claim_is_unknown_and_redacted(response):
    q, _ = queue(response)
    with pytest.raises(RuntimeError, match="delivery; outcome unknown"):
        await q.claim(lease_ms=1000)


async def test_fresh_receipt_returned_and_explicit_server_script_args():
    q, client = queue([b"id", b'{"nested":[1]}', 12345])
    delivery = await q.claim(lease_ms=100)
    args = client.eval.await_args.args
    assert args[0] == scripts.CLAIM
    assert args[1] == 7
    assert str(delivery.receipt) == args[-2]
    assert delivery.task_id == "id"
    assert delivery.payload == {"nested": [1]}
    assert delivery.deadline_ms == 12345
    assert len({key.split("}")[0] for key in q._keys}) == 1


async def test_write_failure_is_redacted_and_cancellation_propagates():
    q, client = queue()
    client.eval.side_effect = OSError("private secret")
    with pytest.raises(RuntimeError, match="outcome unknown") as error:
        await q.enqueue("id", {"secret": 1})
    assert "private" not in str(error.value)
    client.eval.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await q.ack("id", uuid4())


async def test_public_exports():
    from quadkit.tasks import RedisLeaseDelivery
    from quadkit.tasks import RedisLeaseQueue as PublicQueue
    from quadkit.tasks.backends import RedisLeaseDelivery as BackendDelivery
    from quadkit.tasks.backends import RedisLeaseQueue as BackendQueue

    assert PublicQueue is BackendQueue is RedisLeaseQueue
    assert RedisLeaseDelivery is BackendDelivery


async def test_inspection_validates_and_does_not_expose_receipt():
    from quadkit.tasks import RedisLeaseInspection

    q, client = queue([0])
    assert await q.inspect("id") is None
    assert client.eval.await_args.args[0] == scripts.INSPECT
    client.eval.return_value = [1, b'{"a":[1]}', b"255"]
    pending = await q.inspect("id")
    assert pending == RedisLeaseInspection("pending", {"a": [1]}, 255, None)
    pending.payload["a"].append(2)
    assert (await q.inspect("id")).payload == {"a": [1]}
    token = str(uuid4()).encode()
    client.eval.return_value = [2, b"{}", b"0", 123, token]
    active = await q.inspect("id")
    assert active == RedisLeaseInspection("in_flight", {}, 0, 123)
    assert not hasattr(active, "receipt")
    client.eval.return_value = [3, b"{}", b"0", 123, token]
    assert (await q.inspect("id")).state == "expired"


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        [False],
        [0, 1],
        [True],
        [4],
        [1],
        [1, b"[]", b"0"],
        [1, b'{"private":NaN}', b"0"],
        [1, b"{}", b"256"],
        [1, b"{}", b"-1"],
        [1, b"{}", b"0000"],
        [2, b"{}", b"0", True, b"secret"],
        [2, b"{}", b"0", 10, b"secret"],
        [3, b"{}", b"0", 10, str(UUID(int=0)).encode()],
        [2, b"{}", b"0", 2**53, str(uuid4()).encode()],
    ],
)
async def test_inspection_rejects_invalid_or_sensitive_replies(reply):
    q, _ = queue(reply)
    with pytest.raises(RuntimeError, match="Invalid lease queue inspection") as error:
        await q.inspect("id")
    assert "private" not in str(error.value)
    assert "secret" not in str(error.value)


async def test_inspection_rejects_bad_id_before_io():
    q, client = queue()
    with pytest.raises(ValueError, match="task_id"):
        await q.inspect("")
    client.eval.assert_not_awaited()
