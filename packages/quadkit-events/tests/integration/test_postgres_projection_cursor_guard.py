"""PostgreSQL late-commit inversion and the projection rebuild guard."""

import os
from uuid import uuid4

import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import ProjectionRebuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.sql.providers.postgres_provider import PostgresProvider


class Projection(ProjectionProtocol):
    def __init__(self):
        super().__init__()
        self.positions = []
        self.resets = 0

    @property
    def name(self):
        return "p"

    @property
    def handles(self):
        return {Event}

    async def apply(self, event):
        self.positions.append(event.sequence_number)

    async def reset(self):
        self.resets += 1
        self.positions.clear()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"), reason="PostgreSQL required"
)
async def test_default_guard_preserves_projection_and_opt_in_can_skip_late_commit():
    table = f"evt_{uuid4().hex}"
    slow_db = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    fast_db = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await slow_db.connect()
    try:
        await fast_db.connect()
        await slow_db.execute(
            f'CREATE TABLE "{table}" ('
            "global_sequence BIGSERIAL PRIMARY KEY, "
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        slow = PostgresEventStore(PostgresEventStoreConfig(events_table=table), slow_db)
        fast = PostgresEventStore(PostgresEventStoreConfig(events_table=table), fast_db)
        protected = ProjectionManager(fast)
        old = Projection()
        old.positions.append(70)
        old.advance(7)
        protected.register(old)
        unsafe = ProjectionManager(fast, allow_unsafe_sequence_cursors=True)
        projected = Projection()
        unsafe.register(projected)
        async with slow_db.transaction():
            await slow.append("late", [DomainEvent()])
            await fast.append("early", [DomainEvent()])
            with pytest.raises(ProjectionRebuildError, match="skip events"):
                await protected.rebuild("p")
            assert (old.resets, old.positions, old.position, old.status) == (
                0,
                [70],
                7,
                ProjectionStatus.RUNNING,
            )
            assert await unsafe.rebuild("p") == 1
            assert projected.positions == [2]
            assert projected.position == 2
        assert [e.sequence_number async for e in fast.stream_all()] == [1, 2]
        assert await unsafe.resume_rebuild("p") == 0
        assert projected.positions == [2]
        assert projected.position == 2
    finally:
        await fast_db.disconnect()
        await slow_db.execute(f'DROP TABLE IF EXISTS "{table}"')
        await slow_db.disconnect()
