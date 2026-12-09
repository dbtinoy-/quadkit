"""Channel close, backpressure and cancellation behavior."""

import asyncio

import pytest

from quadkit.events.buses._channel import _EventChannel


@pytest.mark.asyncio
async def test_close_wakes_blocked_senders_and_drains_accepted_items():
    channel = _EventChannel[int](capacity=1)
    await channel.send(1)
    senders = [asyncio.create_task(channel.send(i)) for i in range(2, 8)]
    await asyncio.sleep(0)
    assert all(not task.done() for task in senders)
    await channel.close()
    results = await asyncio.wait_for(
        asyncio.gather(*senders, return_exceptions=True), 1
    )
    assert all(isinstance(result, RuntimeError) for result in results)
    assert await channel.receive() == 1
    with pytest.raises(StopAsyncIteration):
        await channel.receive()
    with pytest.raises(StopAsyncIteration):
        await anext(channel)
    with pytest.raises(RuntimeError):
        await channel.send(9)


@pytest.mark.asyncio
async def test_close_wakes_all_waiting_receivers():
    channel = _EventChannel[int]()
    receivers = [asyncio.create_task(channel.receive()) for _ in range(5)]
    await asyncio.sleep(0)
    await channel.close()
    results = await asyncio.wait_for(
        asyncio.gather(*receivers, return_exceptions=True), 1
    )
    assert all(isinstance(result, StopAsyncIteration) for result in results)
    await channel.close()


@pytest.mark.asyncio
async def test_cancelled_blocked_sender_never_enqueues():
    channel = _EventChannel[int](1)
    await channel.send(1)
    sender = asyncio.create_task(channel.send(2))
    await asyncio.sleep(0)
    sender.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sender
    assert await channel.receive() == 1
    await channel.close()
    with pytest.raises(StopAsyncIteration):
        await channel.receive()


@pytest.mark.asyncio
async def test_cancelled_receiver_leaves_future_items_available():
    channel = _EventChannel[int]()
    receiver = asyncio.create_task(channel.receive())
    await asyncio.sleep(0)
    receiver.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiver
    await channel.send(3)
    assert await channel.receive() == 3
