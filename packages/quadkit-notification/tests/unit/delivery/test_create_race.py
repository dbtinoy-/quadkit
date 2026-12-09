"""Concurrent idempotent-create contract for the SQL outbox.

A plain SELECT-then-INSERT dedupe only closes the sequential case: two
concurrent ``create_pending`` calls with the same key both miss the
SELECT and insert duplicate deliveries. The store closes the race in two
layers — an in-process lock (fast path, and the only arbiter on legacy
tables whose unique upgrade is blocked) and a unique index with
loser-reselect (cross-process arbiter). These tests prove each layer
deterministically against a real SQLite provider.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from quadkit.contracts.data.sql.database import provider_dialect

from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.stores import (
    MemoryDeliveryStore,
    SqlDeliveryStore,
)
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


def _keyed_message(key: str) -> DeliveryMessage:
    """Build a minimal keyed delivery message."""
    return DeliveryMessage(
        channel="email",
        recipient="ops@example.com",
        subject="subject",
        body="body",
        idempotency_key=key,
    )


async def _row_count(provider: SQLiteProvider, table: str) -> int:
    """Count outbox rows through the real provider."""
    result = await provider.execute_query(f"SELECT COUNT(*) AS n FROM {table}")
    rows = getattr(result, "rows", [])
    assert isinstance(rows, list)
    assert rows
    return int(rows[0]["n"])


class _DelegatingProvider:
    """Pass-through provider wrapper that observes ``execute_insert``."""

    def __init__(self, inner: SQLiteProvider) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def execute_query(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.execute_query(*args, **kwargs)

    async def execute_insert(self, table: str, data: dict[str, Any]) -> Any:
        return await self._inner.execute_insert(table, data)


async def _connected_provider() -> SQLiteProvider:
    """Open an in-memory SQLite provider."""
    provider = SQLiteProvider(database_path=":memory:")
    await provider.connect()
    return provider


class TestKeyedCreateRace:
    async def test_concurrent_keyed_creates_share_one_delivery(self) -> None:
        """Eight concurrent same-key creates return one id and one row."""
        provider = await _connected_provider()
        try:
            store = SqlDeliveryStore(provider)
            message = _keyed_message("race-key-1")
            ids = await asyncio.gather(
                *(store.create_pending(message) for _ in range(8))
            )
            assert len(set(ids)) == 1
            assert await _row_count(provider, store._table) == 1  # noqa: SLF001
        finally:
            await provider.connection_manager.disconnect()

    async def test_keyed_inserts_serialize_in_process(self) -> None:
        """The create lock keeps concurrent keyed inserts off each other.

        The wrapper forces an interleave inside every insert; without the
        lock all eight tasks would be inside ``execute_insert`` at once.
        """

        class _CountingProvider(_DelegatingProvider):
            def __init__(self, inner: SQLiteProvider) -> None:
                super().__init__(inner)
                self.in_flight = 0
                self.max_in_flight = 0

            async def execute_insert(
                self, table: str, data: dict[str, Any]
            ) -> Any:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
                try:
                    await asyncio.sleep(0)
                    return await self._inner.execute_insert(table, data)
                finally:
                    self.in_flight -= 1

        provider = await _connected_provider()
        try:
            counting = _CountingProvider(provider)
            store = SqlDeliveryStore(counting)  # type: ignore[arg-type]
            message = _keyed_message("race-key-2")
            ids = await asyncio.gather(
                *(store.create_pending(message) for _ in range(8))
            )
            assert counting.max_in_flight == 1
            assert len(set(ids)) == 1
            table = store._table  # noqa: SLF001
            assert await _row_count(provider, table) == 1
        finally:
            await provider.connection_manager.disconnect()

    async def test_lost_create_race_resolves_to_winner(self) -> None:
        """A loser that inserted second returns the winner's delivery id.

        The wrapper lands a concurrent winner's row (same key, its own
        delivery id) just before the first insert runs — the exact
        interleaving a unique-index race produces — deterministically,
        without depending on task scheduling.
        """
        provider = await _connected_provider()
        try:
            raced = False

            class _RacingProvider(_DelegatingProvider):
                async def execute_insert(
                    self, table: str, data: dict[str, Any]
                ) -> Any:
                    nonlocal raced
                    if not raced and data.get("idempotency_key"):
                        raced = True
                        winner = dict(data)
                        winner["delivery_id"] = "winner-id"
                        await self._inner.execute_insert(table, winner)
                    return await self._inner.execute_insert(table, data)

            store = SqlDeliveryStore(_RacingProvider(provider))  # type: ignore[arg-type]
            outer_id = await store.create_pending(_keyed_message("race-key-3"))
            assert raced
            assert outer_id == "winner-id"
            table = store._table  # noqa: SLF001
            assert await _row_count(provider, table) == 1
        finally:
            await provider.connection_manager.disconnect()

    async def test_failed_insert_without_winner_reraises(self) -> None:
        """A real insert failure (no row for the key) propagates unchanged."""

        class _BoomError(Exception):
            pass

        class _FailingProvider(_DelegatingProvider):
            async def execute_insert(
                self, table: str, data: dict[str, Any]
            ) -> Any:
                raise _BoomError("connection reset by peer")

        provider = await _connected_provider()
        try:
            store = SqlDeliveryStore(_FailingProvider(provider))  # type: ignore[arg-type]
            with pytest.raises(_BoomError, match="connection reset by peer"):
                await store.create_pending(_keyed_message("race-key-4"))
        finally:
            await provider.connection_manager.disconnect()

    async def test_duplicate_keys_block_upgrade_without_breaking_boot(
        self,
    ) -> None:
        """Pre-existing dupes warn (not crash) and the store keeps serving."""
        provider = await _connected_provider()
        try:
            bootstrap = SqlDeliveryStore(provider)
            await bootstrap.create_pending(_keyed_message("clean-key"))
            # Rewind to a pre-upgrade table: no unique index, so the racing
            # duplicates a legacy deployment could have collected fit again.
            table = bootstrap._table  # noqa: SLF001
            await provider.execute_query(
                f"DROP INDEX {table}_idempotency_uidx"
            )
            dupe = {
                "delivery_id": "dupe-old",
                "channel": "email",
                "recipient": "a@example.com",
                "subject": "s",
                "body": "b",
                "status": "pending",
                "attempts": 0,
                "last_error": "",
                "message": {"metadata": {}, "idempotency_key": "dupe-key"},
                "idempotency_key": "dupe-key",
                "created_at": datetime.now(UTC),
            }
            await provider.execute_insert(bootstrap._table, dict(dupe))  # noqa: SLF001
            dupe["delivery_id"] = "dupe-new"
            await provider.execute_insert(bootstrap._table, dict(dupe))  # noqa: SLF001

            tables_before = await _row_count(provider, bootstrap._table)  # noqa: SLF001
            assert tables_before == 3

            # A fresh store instance re-runs schema setup against the dirty
            # table: the unique upgrade must warn, not raise.
            store = SqlDeliveryStore(provider)
            records: list[dict[str, Any]] = []

            class _RecordingLogger:
                # The module logger is patched instead of using
                # capture_logs: application boots reconfigure structlog,
                # which silently blinds global captures depending on
                # test order (see test_log_redaction._capture).
                def __getattr__(self, level: str) -> Any:
                    def record(event: str, **kwargs: Any) -> None:
                        records.append({"event": event, **kwargs})

                    return record

            with patch(
                "quadkit.notification.delivery.stores.logger",
                _RecordingLogger(),
            ):
                fresh_id = await store.create_pending(
                    _keyed_message("post-upgrade-key")
                )
            assert fresh_id
            upgrade_warnings = [
                entry
                for entry in records
                if entry.get("event") == "delivery.idempotency_upgrade_blocked"
            ]
            assert len(upgrade_warnings) == 1
            assert upgrade_warnings[0]["table"] == store._table  # noqa: SLF001
        finally:
            await provider.connection_manager.disconnect()

    async def test_memory_store_keyed_creates_are_atomic(self) -> None:
        """Memory dedupe holds no awaits between check and insert (atomic)."""
        store = MemoryDeliveryStore()
        message = _keyed_message("race-key-5")
        ids = await asyncio.gather(
            *(store.create_pending(message) for _ in range(8))
        )
        assert len(set(ids)) == 1
        assert len(store._state) == 1  # noqa: SLF001


class TestProviderWrapperSanity:
    async def test_wrapper_delegates_dialect_and_queries(self) -> None:
        """The test wrapper must not change provider semantics."""
        provider = await _connected_provider()
        try:
            wrapper = _DelegatingProvider(provider)
            assert provider_dialect(wrapper) == provider_dialect(provider)
            assert provider_dialect(wrapper) == "sqlite"
        finally:
            await provider.connection_manager.disconnect()
