"""Opt-in guarded publication using the fenced checkpoint feed identity."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from quadkit.events.stores.postgres.publication import (
    PostgresEventPublication,
    PublicationAudit,
    _positive,
)
from quadkit.events.stores.postgres.transactional_consumer import (
    FencedPublicationConsumer,
)

__all__ = ["GuardedPostgresEventPublication", "GuardedPostgresEventPublisher"]


class GuardedPostgresEventPublisher:
    """Publish under the same relation and retention checks as the fenced consumer.

    Requires fresh publication and fenced-checkpoint schemas already provisioned
    and a dedicated, exclusively owned primary connection. The checks don't
    establish physical database identity, privileges, historical completeness,
    correct topology, or trustworthy feed/counter writers. See the events guide.
    """

    def __init__(
        self,
        connection: Any,
        *,
        checkpoint_table: str,
        metadata_table: str,
        events_table: str,
        feed_table: str,
        counter_table: str,
        feed_id: UUID,
    ) -> None:
        self._guard = FencedPublicationConsumer(
            connection,
            checkpoint_table=checkpoint_table,
            metadata_table=metadata_table,
            events_table=events_table,
            feed_table=feed_table,
            counter_table=counter_table,
            feed_id=feed_id,
        )
        self._publication = PostgresEventPublication(
            connection,
            events_table=events_table,
            feed_table=feed_table,
            counter_table=counter_table,
        )

    async def publish_batch(self, limit: int = 100) -> int:
        """Publish one batch only after validating the locked feed relations.

        Failures or cancellation can follow commit; inspect and reconcile the
        database before retrying. Cancellation invalidates the connection.
        """
        _positive(limit, "limit")
        async with self._guard._transaction():
            count = await self._publication._publish_in_transaction(limit)
        return count  # noqa: RET504 -- transaction exit must complete before success


class GuardedPostgresEventPublication(PostgresEventPublication):
    """Opt-in checked publisher, feed reader, and audit on one dedicated connection.

    Each operation locks and checks the provisioned fenced-feed identity and
    retention configuration. Read/audit use one repeatable-read snapshot.
    Other connections, history and physical database identity remain unverified.
    This does not remove the typed event store's unsafe-cursor guard.
    """

    def __init__(
        self,
        connection: Any,
        *,
        checkpoint_table: str,
        metadata_table: str,
        events_table: str,
        feed_table: str,
        counter_table: str,
        feed_id: UUID,
    ) -> None:
        super().__init__(
            connection,
            events_table=events_table,
            feed_table=feed_table,
            counter_table=counter_table,
        )
        self._guard = FencedPublicationConsumer(
            connection,
            checkpoint_table=checkpoint_table,
            metadata_table=metadata_table,
            events_table=events_table,
            feed_table=feed_table,
            counter_table=counter_table,
            feed_id=feed_id,
        )

    async def publish_batch(self, limit: int = 100) -> int:
        """Publish after guard checks; a failure may follow commit."""
        _positive(limit, "limit")
        async with self._guard._transaction():
            count = await self._publish_in_transaction(limit)
        return count  # noqa: RET504 -- transaction exit must complete before success

    async def read_batch(
        self, after_position: int = 0, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Read a checked page at a single snapshot after validating the feed."""
        _positive(after_position, "after_position", allow_zero=True)
        _positive(limit, "limit")
        async with self._guard._transaction(isolation="repeatable_read"):
            result = await self._read_in_transaction(after_position, limit)
        return result  # noqa: RET504 -- transaction exit must complete before success

    async def audit(self) -> PublicationAudit:
        """Audit the checked feed snapshot, not missing history or future writes."""
        async with self._guard._transaction(isolation="repeatable_read"):
            result = await self._audit_in_transaction()
        return result  # noqa: RET504 -- transaction exit must complete before success
