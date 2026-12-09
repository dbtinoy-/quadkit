"""Input contracts for the opt-in fenced publication primitive."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from quadkit.events.stores.postgres.transactional_consumer import (
    FencedPublicationConsumer,
    PublicationLease,
)


@pytest.fixture
def consumer():
    return FencedPublicationConsumer(
        object(),
        events_table="events",
        feed_table="feed",
        counter_table="counter",
        checkpoint_table="checkpoint",
        metadata_table="meta",
        feed_id=uuid4(),
    )


@pytest.mark.parametrize("name", ["", " ", "x" * 513, 7])
async def test_invalid_names_fail_before_io(consumer, name):
    with pytest.raises(ValueError, match="consumer name"):
        await consumer.claim(name, uuid4())


@pytest.mark.parametrize("duration", [True, float("nan"), float("inf"), 0, 86401, "30"])
async def test_invalid_duration_fails_before_io(consumer, duration):
    with pytest.raises(ValueError, match="lease duration"):
        await consumer.claim("p", uuid4(), duration)


def test_rejects_duplicate_names_and_invalid_uuid():
    with pytest.raises(ValueError, match="distinct"):
        FencedPublicationConsumer(
            object(),
            events_table="same",
            feed_table="same",
            counter_table="c",
            checkpoint_table="p",
            metadata_table="m",
            feed_id=uuid4(),
        )
    with pytest.raises(ValueError, match="feed_id"):
        FencedPublicationConsumer(
            object(),
            events_table="e",
            feed_table="f",
            counter_table="c",
            checkpoint_table="p",
            metadata_table="m",
            feed_id=UUID(int=0),
        )


@pytest.mark.parametrize("position", [-1, True, 2**63, "1"])
async def test_invalid_position_fails_before_io(consumer, position):
    lease = PublicationLease(consumer._feed_id, "p", uuid4(), 1, 0, datetime.now(UTC))
    with pytest.raises(ValueError, match="checkpoint position"):
        await consumer.process_next(lease, position, lambda *_: None)


@pytest.mark.parametrize(
    "manifest",
    [None, (1,), "1", [True], [0], [-1], [2**63], [1, 1], list(range(1, 100_002))],
)
async def test_invalid_migration_manifest_rejected_before_io(consumer, manifest):
    with pytest.raises(ValueError, match="manifest"):
        await consumer.seed_verified_checkpoint("projection", manifest)
