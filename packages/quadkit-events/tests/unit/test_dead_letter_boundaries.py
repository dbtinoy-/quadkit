"""Replay acknowledgements, concurrent replacement, and privacy boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import quadkit.events.buses.dead_letter as module
from quadkit.events.buses.dead_letter import DeadLetterEntry, InMemoryDeadLetterStore
from quadkit.events.buses.event import EventBusImpl
from quadkit.events.config import EventBusConfig
from quadkit.events.exceptions import EventError
from quadkit.result import Err, Ok


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [Err(EventError("private")), None, True, Ok(True)])
async def test_replay_rejects_failed_and_malformed_publish_ack(ack):
    store = InMemoryDeadLetterStore()
    entry = DeadLetterEntry(event_type="PrivateEvent")
    await store.save(entry)
    assert (
        await store.replay(
            entry.entry_id, SimpleNamespace(publish=AsyncMock(return_value=ack))
        )
        is False
    )
    assert (await store.list_entries())[0].replayed is False


@pytest.mark.asyncio
async def test_real_event_bus_rejection_is_not_marked_replayed():
    store = InMemoryDeadLetterStore()
    entry = DeadLetterEntry(event_type="test")
    await store.save(entry)
    bus = EventBusImpl(config=EventBusConfig(allow_no_handlers=False))
    try:
        assert await store.replay(entry.entry_id, bus) is False
        assert (await store.list_entries())[0].replayed is False
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_replay_copies_entry_and_does_not_mark_replacement():
    store = InMemoryDeadLetterStore()
    original = DeadLetterEntry(event_type="test", event_data={"nested": {"value": 1}})
    await store.save(original)
    original.event_data["nested"]["value"] = 2
    listed = (await store.list_entries())[0]
    listed.event_data["nested"]["value"] = 3
    entered, resume = asyncio.Event(), asyncio.Event()

    async def publish(event):
        assert event.nested == {"value": 1}
        entered.set()
        await resume.wait()
        return Ok(None)

    bus = SimpleNamespace(publish=publish)
    task = asyncio.create_task(store.replay(original.entry_id, bus))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await store.replay(original.entry_id, bus) is False
        await store.save(
            DeadLetterEntry(entry_id=original.entry_id, event_type="replacement")
        )
        resume.set()
        assert await task is False
        replacement = (await store.list_entries())[0]
        assert replacement.event_type == "replacement"
        assert replacement.replayed is False
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_replay_can_be_attempted_again():
    store = InMemoryDeadLetterStore()
    entry = DeadLetterEntry(event_type="test")
    await store.save(entry)
    entered = asyncio.Event()

    async def blocked(event):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        store.replay(entry.entry_id, SimpleNamespace(publish=blocked))
    )
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        await store.replay(
            entry.entry_id, SimpleNamespace(publish=AsyncMock(return_value=Ok(None)))
        )
        is True
    )
    assert (await store.list_entries())[0].replayed is True


@pytest.mark.asyncio
async def test_count_is_not_truncated_and_logs_redacted(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)
    store = InMemoryDeadLetterStore()
    for index in range(10001):
        await store.save(
            DeadLetterEntry(
                entry_id=str(index),
                event_type="private-type",
                handler_name="private-handler",
                error="private-error",
            )
        )
    assert await store.get_count("private-type") == 10001
    assert "private-" not in repr(log.mock_calls)
    with pytest.raises(ValueError, match="non-negative"):
        await store.list_entries(limit=-1)


@pytest.mark.asyncio
async def test_real_bus_acceptance_only_marks_enqueue_not_handler_success():
    from quadkit.events.messages.event import Event

    store = InMemoryDeadLetterStore()
    entry = DeadLetterEntry(event_type="test")
    await store.save(entry)
    bus = EventBusImpl(
        config=EventBusConfig(allow_no_handlers=False, retry_failed_handlers=False)
    )
    handled = asyncio.Event()

    async def handler(event):
        handled.set()
        raise RuntimeError("failure after accepted enqueue")

    bus.subscribe(Event, handler)
    try:
        assert await store.replay(entry.entry_id, bus) is True
        await asyncio.wait_for(handled.wait(), 5)
        await bus.flush()
        assert bus.dispatch_errors
        assert (await store.list_entries())[0].replayed is True
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_failed_or_cancelled_result_after_publish_can_repeat():
    store = InMemoryDeadLetterStore()
    entry = DeadLetterEntry(event_type="test")
    await store.save(entry)
    published = []

    async def accepted_then_failed(event):
        published.append(event)
        raise RuntimeError("lost response")

    assert (
        await store.replay(
            entry.entry_id, SimpleNamespace(publish=accepted_then_failed)
        )
        is False
    )
    assert len(published) == 1
    assert not (await store.list_entries())[0].replayed
    assert (
        await store.replay(
            entry.entry_id, SimpleNamespace(publish=AsyncMock(return_value=Ok(None)))
        )
        is True
    )
