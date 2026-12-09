"""TTL enforcement regressions for memory backends."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from quadkit.ai.memory.backends.in_memory import InMemoryMemoryBackend
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery


def _entry(entry_id: str, *, age_seconds: int = 0) -> MemoryEntry:
    return MemoryEntry(
        id=entry_id,
        owner_id="owner-1",
        content=f"content-{entry_id}",
        role="user",
        timestamp=datetime.now(UTC) - timedelta(seconds=age_seconds),
        importance=0.5,
    )


@pytest.mark.asyncio
async def test_in_memory_backend_ttl_filters_retrieve_and_recent() -> None:
    backend = InMemoryMemoryBackend(ttl_seconds=10)
    await backend.store(_entry("fresh", age_seconds=1))
    await backend.store(_entry("stale", age_seconds=60))

    results = await backend.retrieve(MemoryQuery(owner_id="owner-1", query="content"))
    recent = await backend.get_recent(10, "owner-1")

    assert [r.entry.id for r in results] == ["fresh"]
    assert [e.id for e in recent] == ["fresh"]


@pytest.mark.asyncio
async def test_in_memory_backend_ttl_zero_disables_expiry() -> None:
    backend = InMemoryMemoryBackend(ttl_seconds=0)
    await backend.store(_entry("old", age_seconds=60))

    recent = await backend.get_recent(10, "owner-1")

    assert [e.id for e in recent] == ["old"]


@pytest.mark.asyncio
async def test_ttl_measures_age_against_the_ambient_clock() -> None:
    """A frozen clock must not expire entries written under it.

    Entries are stamped with ``quadkit.primitives.clock``, but the TTL check
    compared them against raw ``datetime.now``. Under a frozen clock the two
    disagree by however far the freeze sits from wall time, so live entries
    read as long expired and simply vanish from retrieval — recall returned
    nothing, with no error anywhere to explain it. Production was unaffected
    only because the default clock *is* wall time; the bug was invisible
    until something froze it.
    """
    from quadkit.primitives import clock
    from quadkit.testing.clock import FixedClock

    frozen = datetime(2026, 1, 1, tzinfo=UTC)
    backend = InMemoryMemoryBackend(ttl_seconds=10)

    with clock.use(FixedClock(frozen)):
        await backend.store(
            MemoryEntry(
                id="frozen",
                owner_id="owner-1",
                content="content-frozen",
                role="user",
                timestamp=clock.now(),
            )
        )

        results = await backend.retrieve(
            MemoryQuery(owner_id="owner-1", query="content")
        )
        recent = await backend.get_recent(10, "owner-1")

    assert [r.entry.id for r in results] == ["frozen"]
    assert [e.id for e in recent] == ["frozen"]


@pytest.mark.asyncio
async def test_ttl_still_expires_entries_under_a_frozen_clock() -> None:
    """Moving the frozen clock forward must still expire the entry.

    The point of keying aging off the ambient clock is that it stays
    *measurable*, not that it stops measuring — otherwise this would trade
    one silent failure for another.
    """
    from quadkit.primitives import clock
    from quadkit.testing.clock import FixedClock

    backend = InMemoryMemoryBackend(ttl_seconds=10)
    written_at = datetime(2026, 1, 1, tzinfo=UTC)

    with clock.use(FixedClock(written_at)):
        await backend.store(
            MemoryEntry(
                id="frozen",
                owner_id="owner-1",
                content="content-frozen",
                role="user",
                timestamp=clock.now(),
            )
        )

    later = written_at + timedelta(seconds=60)
    with clock.use(FixedClock(later)):
        results = await backend.retrieve(
            MemoryQuery(owner_id="owner-1", query="content")
        )

    assert results == []
