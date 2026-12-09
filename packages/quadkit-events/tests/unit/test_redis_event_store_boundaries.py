"""Redis event data validation and ambiguous write boundaries."""

from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis import RedisEventStore


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [True, -1, 1.5, "bad", '"2"', b"[]"])
async def test_corrupt_version_fails_closed(raw):
    state = type("State", (), {})()
    state.get = AsyncMock(return_value=raw)
    with pytest.raises(EventStoreError, match="version"):
        await RedisEventStore(state).get_stream_version("a")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '"bad"',
        '[{"version":0}]',
        '[{"version":1},{"version":1}]',
        "[true]",
        "b'[]'",
    ],
)
async def test_corrupt_event_lists_fail_closed(raw):
    state = type("State", (), {})()
    state.get = AsyncMock(return_value=raw)
    with pytest.raises(EventStoreError, match="event data"):
        await RedisEventStore(state).read("a")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["{}", "[1]", '["a","a"]', "b'[]'"])
async def test_corrupt_index_fails_closed(raw):
    state = type("State", (), {})()
    state.get = AsyncMock(return_value=raw)
    with pytest.raises(EventStoreError, match="stream index"):
        await RedisEventStore(state)._get_stream_ids()


@pytest.mark.asyncio
async def test_invalid_ack_stops_remaining_writes_and_reports_ambiguity():
    state = type("State", (), {})()
    state.get = AsyncMock(return_value=None)
    state.set = AsyncMock(return_value=True)
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await RedisEventStore(state).append("a", [Event()], 0)
    assert state.set.await_count == 1


@pytest.mark.asyncio
async def test_non_contiguous_retained_history_fails_closed():
    state = type("State", (), {})()
    state.get = AsyncMock(return_value='[{"version":1},{"version":3}]')
    with pytest.raises(EventStoreError, match="event data"):
        await RedisEventStore(state).read("a")


@pytest.mark.asyncio
async def test_independent_reads_can_observe_a_transient_mismatch():
    """A consistency failure does not prove corruption while a writer runs."""
    data = {
        "quadkit:events:a:events": '[{"version":1}]',
        "quadkit:events:a:version": "0",
    }
    state = type("State", (), {})()
    state.get = AsyncMock(side_effect=data.get)
    store = RedisEventStore(state)
    with pytest.raises(EventStoreError, match="inconsistent"):
        await store.read("a")
    data["quadkit:events:a:version"] = "1"
    assert (await store.read("a"))[0].version == 1
