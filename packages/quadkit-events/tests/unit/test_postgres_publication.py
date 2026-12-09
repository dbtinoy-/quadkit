"""Validation and privacy at the post-commit publication boundary."""

from unittest.mock import MagicMock

import pytest

from quadkit.contracts.data.sql.sql import InvalidIdentifierError
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.postgres.publication import PostgresEventPublication


def publication():
    conn = MagicMock()
    conn.is_in_transaction.return_value = False
    return PostgresEventPublication(
        conn, events_table="events", feed_table="feed", counter_table="counter"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, -1, 2**63, "1", None])
async def test_invalid_bounds_fail_before_connection(bad):
    pub = publication()
    with pytest.raises(ValueError, match="limit"):
        await pub.publish_batch(bad)
    with pytest.raises(ValueError, match="after_position"):
        await pub.read_batch(bad)
    pub._connection.is_in_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_positive_limit_and_idle_connection_required():
    pub = publication()
    with pytest.raises(ValueError, match="limit"):
        await pub.publish_batch(0)
    with pytest.raises(ValueError, match="limit"):
        await pub.read_batch(0, 0)
    pub._connection.is_in_transaction.return_value = True
    for operation in (pub.publish_batch(), pub.read_batch(), pub.audit()):
        with pytest.raises(EventStoreError, match="dedicated idle"):
            await operation


def test_distinct_safe_table_names_required():
    with pytest.raises(ValueError, match="distinct"):
        PostgresEventPublication(
            MagicMock(), events_table="feed", feed_table="feed", counter_table="counter"
        )
    with pytest.raises(InvalidIdentifierError):
        PostgresEventPublication(
            MagicMock(),
            events_table="events; DROP TABLE feed",
            feed_table="feed",
            counter_table="counter",
        )


@pytest.mark.asyncio
async def test_malformed_connection_state_and_private_errors_fail_closed():
    pub = publication()
    pub._connection.is_in_transaction.return_value = None
    with pytest.raises(EventStoreError, match="Invalid publication connection"):
        await pub.audit()
    pub._connection.is_in_transaction.side_effect = OSError("private detail")
    with pytest.raises(EventStoreError, match="inspect publication") as exc:
        await pub.audit()
    assert "private" not in str(exc.value)
    assert exc.value.__suppress_context__


@pytest.mark.asyncio
async def test_cancellation_waiting_for_local_lock_does_not_terminate_connection():
    import asyncio

    pub = publication()
    await pub._lock.acquire()
    task = asyncio.create_task(pub.audit())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pub._lock.release()
    pub._connection.terminate.assert_not_called()
    assert pub._cancelled is False


def test_guarded_publication_exports_and_validates_config():
    from uuid import UUID, uuid4

    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    conn = MagicMock()
    args = {
        "events_table": "events",
        "feed_table": "feed",
        "counter_table": "counter",
        "checkpoint_table": "cp",
        "metadata_table": "meta",
        "feed_id": uuid4(),
    }
    with pytest.raises(ValueError, match="distinct"):
        GuardedPostgresEventPublisher(conn, **{**args, "metadata_table": "feed"})
    with pytest.raises(ValueError, match="feed_id"):
        GuardedPostgresEventPublisher(conn, **{**args, "feed_id": UUID(int=0)})
    conn.is_in_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_guarded_publication_rejects_invalid_limit_and_active_connection():
    from uuid import uuid4

    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    conn = MagicMock()
    publisher = GuardedPostgresEventPublisher(
        conn,
        events_table="events",
        feed_table="feed",
        counter_table="counter",
        checkpoint_table="cp",
        metadata_table="meta",
        feed_id=uuid4(),
    )
    for value in (0, True, -1, 2**63):
        with pytest.raises(ValueError, match="limit"):
            await publisher.publish_batch(value)
    conn.is_in_transaction.assert_not_called()
    conn.is_in_transaction.return_value = True
    with pytest.raises(EventStoreError, match="dedicated idle"):
        await publisher.publish_batch()


@pytest.mark.asyncio
async def test_guarded_full_publication_rejects_invalid_bounds_before_touching_connection():
    from uuid import uuid4

    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    conn = MagicMock()
    guarded = GuardedPostgresEventPublication(
        conn,
        events_table="events",
        feed_table="feed",
        counter_table="counter",
        checkpoint_table="cp",
        metadata_table="meta",
        feed_id=uuid4(),
    )
    for value in (True, -1, 2**63, "1"):
        with pytest.raises(ValueError, match="limit"):
            await guarded.publish_batch(value)
        with pytest.raises(ValueError, match="after_position"):
            await guarded.read_batch(value)
    with pytest.raises(ValueError, match="limit"):
        await guarded.read_batch(limit=0)
    conn.is_in_transaction.assert_not_called()
    conn.is_in_transaction.return_value = True
    for call in (guarded.publish_batch(), guarded.read_batch(), guarded.audit()):
        with pytest.raises(EventStoreError, match="dedicated idle"):
            await call
