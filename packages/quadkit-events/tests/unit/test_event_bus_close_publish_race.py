"""Actual bus shutdown versus publisher backpressure and handler lookup."""

import asyncio
from uuid import uuid4

from bus_test_support import make_domain_event
import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.buses.event import EventBusImpl
from quadkit.events.config import EventBusConfig


@pytest.mark.asyncio
async def test_close_rejects_blocked_publish_but_drains_accepted_events():
    bus = EventBusImpl(
        config=EventBusConfig(max_queue_per_subscriber=1, parallel_dispatch=False)
    )
    started, release = asyncio.Event(), asyncio.Event()
    handled = []

    async def handler(event):
        handled.append(event)
        started.set()
        await release.wait()

    bus.subscribe(DomainEvent, handler)
    events = [make_domain_event(aggregate_id=uuid4()) for _ in range(3)]
    assert (await bus.publish(events[0])).is_ok()
    await started.wait()
    assert (await bus.publish(events[1])).is_ok()
    blocked = asyncio.create_task(bus.publish(events[2]))
    await asyncio.sleep(0)
    assert not blocked.done()
    closing = asyncio.create_task(bus.close(timeout=2))
    result = await asyncio.wait_for(blocked, 1)
    assert result.is_err()
    release.set()
    await asyncio.wait_for(closing, 1)
    assert handled == events[:2]
    assert all(task.done() for task in bus._background_tasks)


@pytest.mark.asyncio
async def test_close_during_handler_lookup_does_not_start_new_channel():
    bus = EventBusImpl()
    entered, resume = asyncio.Event(), asyncio.Event()

    async def lookup(_event_type):
        entered.set()
        await resume.wait()
        return [lambda _event: None]

    bus._get_handlers_for_event = lookup
    publishing = asyncio.create_task(
        bus.publish(make_domain_event(aggregate_id=uuid4()))
    )
    await entered.wait()
    await bus.close()
    resume.set()
    assert (await publishing).is_err()
    assert not bus._event_channels
    assert not bus._background_tasks
