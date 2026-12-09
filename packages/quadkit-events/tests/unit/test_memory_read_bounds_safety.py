"""Invalid stream bounds must not silently return or discard partial history."""

from __future__ import annotations

import pytest

from quadkit.events.messages.event import Event
from quadkit.events.stores.memory import InMemoryEventStore


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, True, 1.5, "1", [], {}])
@pytest.mark.parametrize("field", ["from_version", "to_version", "limit"])
async def test_read_rejects_bad_bounds_before_returning_history(bad, field):
    store = InMemoryEventStore()
    await store.append("s", [Event(), Event(), Event()])
    with pytest.raises(ValueError, match=field):
        await store.read("s", **{field: bad})
    assert len(await store.read("s")) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, True, 1.5, "1", None])
async def test_invalid_compaction_cannot_remove_history(bad):
    store = InMemoryEventStore()
    await store.append("s", [Event(), Event()])
    with pytest.raises(ValueError, match="up_to_version"):
        await store.compact("s", bad)
    with pytest.raises(ValueError, match="up_to_version"):
        await store.compact("missing", bad)
    assert len(await store.read("s")) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, True, 1.5, "1"])
async def test_invalid_expected_version_fails_even_for_empty_batch(bad):
    store = InMemoryEventStore()
    await store.append("s", [Event()])
    with pytest.raises(ValueError, match="expected_version"):
        await store.append("s", [], expected_version=bad)
    with pytest.raises(ValueError, match="expected_version"):
        await store.append("s", [Event()], expected_version=bad)
    assert await store.get_stream_version("s") == 1


@pytest.mark.asyncio
async def test_valid_zero_and_empty_ranges_preserved():
    store = InMemoryEventStore()
    await store.append("s", [Event(), Event()])
    assert len(await store.read("s", from_version=0)) == 2
    assert await store.read("s", limit=0) == []
    assert await store.read("s", from_version=2, to_version=1) == []
    assert await store.compact("s", 0) == 0
