"""SQL outbox mutations require explicit single-row acknowledgements."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.domain.events import DomainEvent
from quadkit.result import Ok
from quadkit.sql.orm import SessionExecutor, SessionmakerExecutor
from quadkit.sql.outbox import OutboxStorageError, SQLOutboxStore


@dataclass(init=False, frozen=True)
class Event(DomainEvent):
    value: int = 1


def _result(success: Any, rows: Any = None, count: int = 0) -> QueryResult:
    return QueryResult(
        rows=rows if rows is not None else [],
        row_count=count,
        execution_time=0,
        success=success,
        error_message="sensitive backend detail",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["append", "delivered", "failed"])
@pytest.mark.parametrize(
    "count", [None, True, False, 0, -1, 2, 1.0, "1", _result(False)]
)
async def test_reject_invalid_mutation_acknowledgements(
    operation: str, count: Any
) -> None:
    db = MagicMock()
    db.execute_with_rowcount = AsyncMock(return_value=count)
    store = SQLOutboxStore(db)

    async def mutate() -> None:
        if operation == "append":
            await store.append_batch([Event()])
        elif operation == "delivered":
            await store.mark_delivered("event")
        else:
            await store.mark_failed("event", "reason")

    with pytest.raises(OutboxStorageError, match="unknown outcome") as caught:
        await mutate()
    assert "sensitive backend detail" not in str(caught.value)
    db.execute_with_rowcount.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_capability_does_not_use_unchecked_execute() -> None:
    class Legacy:
        def __init__(self) -> None:
            self.execute = AsyncMock()

    db = Legacy()
    with pytest.raises(OutboxStorageError, match="row-count capability"):
        await SQLOutboxStore(db).append_batch([Event()])
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [False, True, 1, "ok", _result(False), _result(1)])
async def test_schema_rejects_unsuccessful_or_malformed_results(ack: Any) -> None:
    db = MagicMock()
    db.execute = AsyncMock(return_value=ack)
    with pytest.raises(OutboxStorageError, match="schema creation") as caught:
        await SQLOutboxStore(db).create_table()
    assert "sensitive backend detail" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [None, _result(True)])
async def test_schema_accepts_explicit_success_shapes(ack: Any) -> None:
    db = MagicMock()
    db.execute = AsyncMock(return_value=ack)
    await SQLOutboxStore(db).create_table()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [_result(False), _result(None), None, (), {}])
async def test_failed_pending_reads_are_not_reported_as_empty(result: Any) -> None:
    db = MagicMock()
    db.fetch_all = AsyncMock(return_value=result)
    with pytest.raises(OutboxStorageError, match="pending read") as caught:
        await SQLOutboxStore(db).fetch_pending()
    assert "sensitive backend detail" not in str(caught.value)


@pytest.mark.asyncio
async def test_query_result_read_accepts_success() -> None:
    row = {
        "id": "1",
        "event_type": "Event",
        "payload": "{}",
        "status": "pending",
        "created_at": "time",
    }
    db = MagicMock()
    db.fetch_all = AsyncMock(return_value=_result(True, [row], 1))
    assert await SQLOutboxStore(db).fetch_pending() == [row]


@pytest.mark.asyncio
async def test_cancellation_during_mutation_propagates() -> None:
    db = MagicMock()
    db.execute_with_rowcount = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await SQLOutboxStore(db).mark_delivered("id")


@pytest.mark.asyncio
async def test_real_sqlite_settlement_rejects_missing_and_already_settled(
    tmp_path: Any,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'state.db'}")
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        executor = SessionmakerExecutor(factory)
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Event()])
        event_id = (await store.fetch_pending())[0]["id"]
        await store.mark_delivered(event_id)
        with pytest.raises(OutboxStorageError):
            await store.mark_failed(event_id, "stale")
        with pytest.raises(OutboxStorageError):
            await store.mark_delivered("missing")
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert row == {"status": "delivered", "error": None}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_sqlite_transaction_rolls_back_batch_failure(tmp_path: Any) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'atomic.db'}")
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        store = SQLOutboxStore(SessionmakerExecutor(factory))
        await store.create_table()
        generator = MagicMock()
        generator.generate.return_value = "same-id"
        from sqlalchemy.exc import IntegrityError

        async with factory() as session:
            with pytest.raises(IntegrityError):
                async with session.begin():
                    await SQLOutboxStore(
                        SessionExecutor(session), id_generator=generator
                    ).append_batch([Event(), Event()])
        assert await store.fetch_pending() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, -1, True, "1", 1.0])
async def test_session_executor_rejects_invalid_driver_rowcount(count: Any) -> None:
    result = MagicMock()
    result.rowcount = count
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    with pytest.raises(RuntimeError, match="row count is unavailable"):
        await SessionExecutor(session).execute_with_rowcount(
            "UPDATE t SET x = 1", trusted=True
        )


@pytest.mark.asyncio
async def test_session_rowcount_preserves_raw_sql_trust_requirement() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    with pytest.raises(ValueError, match="trusted=True"):
        await SessionExecutor(session).execute_with_rowcount("UPDATE t SET x = 1")
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_sqlite_settlements_cannot_overwrite_each_other(
    tmp_path: Any,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        store = SQLOutboxStore(SessionmakerExecutor(factory))
        await store.create_table()
        await store.append_batch([Event()])
        event_id = (await store.fetch_pending())[0]["id"]
        results = await asyncio.gather(
            store.mark_delivered(event_id),
            store.mark_failed(event_id, "publish_failed"),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, OutboxStorageError) for result in results) == 1
        executor = SessionmakerExecutor(factory)
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert (row["status"], row["error"]) in [
            ("delivered", None),
            ("failed", "publish_failed"),
        ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bad_ack_after_real_commit_is_reported_as_unknown(tmp_path: Any) -> None:
    from quadkit.sql.outbox import OutboxPublisher, OutboxSettlementError

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'unknown.db'}")
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        executor = SessionmakerExecutor(factory)
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Event()])
        original = executor.execute_with_rowcount

        async def commit_then_malformed(*args: Any, **kwargs: Any) -> Any:
            await original(*args, **kwargs)
            return None

        executor.execute_with_rowcount = commit_then_malformed
        bus = MagicMock()
        bus.publish_raw = AsyncMock(return_value=Ok(None))
        with pytest.raises(OutboxSettlementError, match="unknown outcome"):
            await OutboxPublisher(store, bus, batch_size=1).drain()
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert row == {"status": "delivered", "error": None}
        bus.publish_raw.assert_awaited_once()
    finally:
        await engine.dispose()
