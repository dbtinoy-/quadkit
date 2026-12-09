"""Close must linearize with backpressured sends on the owning event loop."""

import asyncio
import contextvars

import pytest

from quadkit.concurrency import BoundedChannel
from quadkit.concurrency.exceptions import ChannelClosedError


@pytest.mark.asyncio
async def test_close_rejects_all_blocked_senders_without_losing_accepted_item():
    channel = BoundedChannel[int](1)
    await channel.send(1)
    waiting = [asyncio.create_task(channel.send(i)) for i in range(2, 12)]
    await asyncio.sleep(0)
    assert all(not task.done() for task in waiting)
    await channel.close()
    results = await asyncio.wait_for(
        asyncio.gather(*waiting, return_exceptions=True), 1
    )
    assert all(isinstance(item, ChannelClosedError) for item in results)
    assert await channel.receive() == 1
    with pytest.raises(ChannelClosedError):
        await channel.receive()


@pytest.mark.asyncio
async def test_cancelled_blocked_send_does_not_enqueue():
    channel = BoundedChannel[int](1)
    await channel.send(1)
    task = asyncio.create_task(channel.send(2))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await channel.receive() == 1
    assert channel.is_empty


@pytest.mark.asyncio
async def test_receive_nowait_unblocks_sender_and_retains_context():
    channel = BoundedChannel[int](1)
    variable = contextvars.ContextVar("test-channel-context", default="default")
    await channel.send(1)
    variable.set("sender")
    task = asyncio.create_task(channel.send(2))
    await asyncio.sleep(0)
    assert channel.receive_nowait() == 1
    await asyncio.wait_for(task, 1)
    variable.set("receiver")
    assert await channel.receive() == 2
    assert variable.get() == "sender"
