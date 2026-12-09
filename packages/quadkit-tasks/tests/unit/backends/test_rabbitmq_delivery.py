"""RabbitMQ delivery collision and malformed-message handling using driver fakes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.serialization import dumps
from quadkit.tasks.backends import rabbitmq
from quadkit.tasks.models.job import JobProtocol


def _queue() -> rabbitmq.RabbitMQTaskQueue:
    queue = rabbitmq.RabbitMQTaskQueue.__new__(rabbitmq.RabbitMQTaskQueue)
    queue.queue_name = "test"
    queue.connection = AsyncMock()
    queue.channel = AsyncMock()
    queue.queue = AsyncMock()
    queue._in_flight = {}
    queue._hooks = None
    queue._connection_lock = asyncio.Lock()
    return queue


def _message(body: bytes) -> SimpleNamespace:
    return SimpleNamespace(body=body, ack=AsyncMock(), nack=AsyncMock())


async def test_duplicate_delivery_does_not_replace_original() -> None:
    """A duplicate ID is requeued without replacing the active message."""
    queue = _queue()
    original = _message(dumps(JobProtocol(id="id", name="first").to_dict()))
    duplicate = _message(dumps(JobProtocol(id="id", name="second").to_dict()))
    queue.queue.get.side_effect = [original, duplicate]
    job = await queue.dequeue()
    assert job is not None
    assert job.name == "first"
    with pytest.raises(RuntimeError, match="Duplicate in-flight"):
        await queue.dequeue()
    duplicate.nack.assert_awaited_once_with(requeue=True)
    assert queue._in_flight["id"] is original
    await queue.ack("id")
    original.ack.assert_awaited_once()
    duplicate.ack.assert_not_awaited()


@pytest.mark.parametrize(
    "body", [b"not json", b"[]", b"{}", b'{"id":" ","status":"pending"}']
)
async def test_invalid_delivery_is_requeued(body: bytes) -> None:
    """A malformed message is negatively acknowledged, not leaked in flight."""
    queue = _queue()
    message = _message(body)
    queue.queue.get.return_value = message
    with pytest.raises((ValueError, TypeError)):
        await queue.dequeue()
    message.nack.assert_awaited_once_with(requeue=True)
    assert queue._in_flight == {}


async def test_negative_ack_and_missing_settlement() -> None:
    """A valid nack reaches the message and an unknown ID raises."""
    queue = _queue()
    message = _message(dumps(JobProtocol(id="id", name="work").to_dict()))
    queue.queue.get.return_value = message
    assert await queue.dequeue() is not None
    await queue.nack("id", requeue=True)
    message.nack.assert_awaited_once_with(requeue=True)
    with pytest.raises(RuntimeError, match="delivery missing"):
        await queue.ack("id")
    with pytest.raises(RuntimeError, match="delivery missing"):
        await queue.nack("id")


async def test_close_clears_stale_local_deliveries() -> None:
    """Closing a channel discards local handles after broker-side release."""
    queue = _queue()
    message = _message(dumps(JobProtocol(id="id", name="work").to_dict()))
    queue.queue.get.return_value = message
    assert await queue.dequeue() is not None
    channel = queue.channel
    await queue.close()
    channel.close.assert_awaited_once()
    assert queue._in_flight == {}
    with pytest.raises(RuntimeError, match="delivery missing"):
        await queue.ack("id")


async def test_empty_queue_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The known driver empty signal remains an ordinary empty dequeue."""

    class EmptyError(Exception):
        pass

    monkeypatch.setattr(
        rabbitmq,
        "aio_pika",
        SimpleNamespace(exceptions=SimpleNamespace(QueueEmpty=EmptyError)),
    )
    queue = _queue()
    queue.queue.get.side_effect = EmptyError()
    assert await queue.dequeue() is None


async def test_publish_requires_confirmation_and_does_not_emit_success_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing or negative confirm cannot be reported as accepted."""
    from unittest.mock import MagicMock

    queue = _queue()
    queue._emit_action = AsyncMock()
    monkeypatch.setattr(
        rabbitmq,
        "aio_pika",
        SimpleNamespace(
            Message=MagicMock(), DeliveryMode=SimpleNamespace(PERSISTENT=2)
        ),
    )
    monkeypatch.setattr(rabbitmq, "_is_publish_ack", lambda value: value == "ack")
    for confirmation in (None, "nack", False):
        queue.channel.default_exchange.publish.return_value = confirmation
        with pytest.raises(RuntimeError, match="publish outcome is unknown"):
            await queue.enqueue(JobProtocol(id="id", name="work"))
    queue._emit_action.assert_not_awaited()
    queue.channel.default_exchange.publish.return_value = "ack"
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).unwrap() == "id"
    assert queue.channel.default_exchange.publish.await_args.kwargs == {
        "routing_key": "test",
        "mandatory": True,
    }
    queue._emit_action.assert_awaited_once()


async def test_publish_freezes_job_before_await(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent caller mutations cannot change a published ID or its receipt."""
    from unittest.mock import MagicMock

    from quadkit.serialization import loads

    queue = _queue()
    entered, resume = asyncio.Event(), asyncio.Event()

    async def publish(*_args: object, **_kwargs: object) -> str:
        entered.set()
        await resume.wait()
        return "ack"

    queue.channel.default_exchange.publish.side_effect = publish
    constructor = MagicMock(side_effect=SimpleNamespace)
    monkeypatch.setattr(
        rabbitmq,
        "aio_pika",
        SimpleNamespace(
            Message=constructor, DeliveryMode=SimpleNamespace(PERSISTENT=2)
        ),
    )
    monkeypatch.setattr(rabbitmq, "_is_publish_ack", lambda value: value == "ack")
    job = JobProtocol(id="original", name="work", kwargs={"value": 1})
    pending = asyncio.create_task(queue.enqueue(job))
    await asyncio.wait_for(entered.wait(), 2)
    job.id = "changed"
    job.kwargs["value"] = 2
    resume.set()
    assert (await pending).unwrap() == "original"
    assert loads(constructor.call_args.kwargs["body"])["id"] == "original"
    assert loads(constructor.call_args.kwargs["body"])["kwargs"] == {"value": 1}


def test_publish_ack_check_uses_real_amqp_frames() -> None:
    """Only a positive publisher confirmation frame is accepted."""
    basic = pytest.importorskip("aiormq").spec.Basic
    assert rabbitmq._is_publish_ack(basic.Ack())
    assert not rabbitmq._is_publish_ack(basic.Nack())
    assert not rabbitmq._is_publish_ack(None)


async def test_connection_requires_confirms_and_return_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Channels are configured to surface unroutable mandatory messages."""
    queue = _queue()
    queue.connection = None
    connection = AsyncMock()
    channel = AsyncMock()
    connection.channel.return_value = channel
    fake = SimpleNamespace(connect_robust=AsyncMock(return_value=connection))
    monkeypatch.setattr(rabbitmq, "aio_pika", fake)
    queue.amqp_url = "amqp://example"
    await queue._ensure_connection()
    connection.channel.assert_awaited_once_with(
        publisher_confirms=True, on_return_raises=True
    )


async def test_concurrent_connection_initialization_is_single_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workers share one fully initialized channel, even during slow connects."""
    queue = _queue()
    queue.connection = None
    queue.channel = None
    queue.queue = None
    queue.amqp_url = "amqp://example"
    entered, resume = asyncio.Event(), asyncio.Event()
    connection = AsyncMock()

    async def connect(_url: str) -> object:
        entered.set()
        await resume.wait()
        return connection

    connect_mock = AsyncMock(side_effect=connect)
    monkeypatch.setattr(
        rabbitmq, "aio_pika", SimpleNamespace(connect_robust=connect_mock)
    )
    pending = [asyncio.create_task(queue._ensure_connection()) for _ in range(8)]
    await asyncio.wait_for(entered.wait(), 2)
    resume.set()
    await asyncio.gather(*pending)
    connect_mock.assert_awaited_once()
    connection.channel.assert_awaited_once()
    assert queue.queue is not None


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_initialization_closes_connection_and_can_retry(
    cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A channel declaration failure or cancellation cannot publish partial state."""
    queue = _queue()
    queue.connection = None
    queue.channel = None
    queue.queue = None
    queue.amqp_url = "amqp://example"
    entered = asyncio.Event()
    bad, good = AsyncMock(), AsyncMock()

    async def fail_declaration(*_args: object, **_kwargs: object) -> object:
        entered.set()
        if cancel:
            await asyncio.Event().wait()
        raise ConnectionError("unavailable")

    bad.channel.return_value.declare_queue.side_effect = fail_declaration
    connector = AsyncMock(side_effect=[bad, good])
    monkeypatch.setattr(rabbitmq, "aio_pika", SimpleNamespace(connect_robust=connector))
    pending = asyncio.create_task(queue._ensure_connection())
    await asyncio.wait_for(entered.wait(), 2)
    if cancel:
        pending.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else ConnectionError):
        await pending
    bad.close.assert_awaited_once()
    assert queue.connection is None
    assert queue.channel is None
    assert queue.queue is None
    await queue._ensure_connection()
    assert queue.connection is good


async def test_failed_release_does_not_mask_the_refusal_reason() -> None:
    """A nack that fails must not replace the error explaining the refusal.

    A closed channel is both why the payload is suspect and why the release
    fails, so letting the nack exception escape would report "channel closed"
    and discard the decode error that says what the broker actually sent.
    """
    queue = _queue()
    message = SimpleNamespace(
        body=b"not-json-at-all",
        ack=AsyncMock(),
        nack=AsyncMock(side_effect=RuntimeError("channel closed")),
    )
    queue.queue.get = AsyncMock(return_value=message)
    with pytest.raises(Exception) as caught:  # noqa: PT011 — asserting the type below
        await queue.dequeue()
    # The original decode failure survives; the transport error does not win.
    assert type(caught.value).__name__ == "JSONDecodeError"
    assert "channel closed" not in str(caught.value)
    message.nack.assert_awaited_once_with(requeue=True)
