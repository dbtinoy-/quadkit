"""Unit tests for the SQL audit store's persistence contract."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.governance.audit.database import DatabaseAuditStore, _sanitize_metadata
from quadkit.ai.governance.audit.models import AuditEventType, AuditQuery
from quadkit.contracts.ai.governance import AIAuditEvent


class _Database:
    def __init__(self, query_rows: list[dict] | None = None) -> None:
        self.execute = AsyncMock()
        self.execute_query = AsyncMock(
            return_value=SimpleNamespace(rows=query_rows or [])
        )


@pytest.mark.asyncio
async def test_record_creates_table_redacts_pii_and_emits_meta_audit() -> None:
    db = _Database()
    audit_logger = MagicMock()
    audit_logger.log = AsyncMock()
    store = DatabaseAuditStore(db, audit_logger=audit_logger)
    event = AIAuditEvent(
        event_type=AuditEventType.LLM_CALL,
        model="gpt-4",
        provider="openai",
        user_id="user-1",
        tokens=12,
        cost=0.02,
        latency_ms=4.5,
        metadata={"prompt": "secret", "request_id": "r-1"},
    )

    await store.record(event)
    await store.record(event)

    assert db.execute.await_count == 3
    insert_params = db.execute.await_args_list[1].args[1]
    assert '"[REDACTED]"' in insert_params[-1]
    assert '"r-1"' in insert_params[-1]
    assert audit_logger.log.await_count == 2
    assert audit_logger.log.await_args.kwargs == {}


def test_sanitize_metadata_is_case_insensitive() -> None:
    encoded = _sanitize_metadata({"CONTENT": "private", "safe": 3})
    assert '"[REDACTED]"' in encoded
    assert '"safe":3' in encoded


def test_sanitize_metadata_redacts_secret_keys() -> None:
    encoded = _sanitize_metadata(
        {
            "api_key": "sk-secret",
            "authorization": "Bearer token",
            "access_token": "tok",
            "client_secret": "secret",
            "safe": "ok",
        }
    )
    assert "sk-secret" not in encoded
    assert "Bearer token" not in encoded
    assert '"safe":"ok"' in encoded or '"safe": "ok"' in encoded


@pytest.mark.asyncio
async def test_query_builds_filters_and_rehydrates_rows() -> None:
    row = {
        "event_id": "evt-1",
        "event_type": "llm_call",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "model": "gpt-4",
        "provider": "openai",
        "user_id": "user-1",
        "status": "success",
        "tokens": 12,
        "cost": 0.02,
        "latency_ms": 4.5,
        "metadata": '{"safe": 1}',
    }
    db = _Database([row])
    store = DatabaseAuditStore(db)
    query = AuditQuery(
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 1, tzinfo=UTC),
        event_types=[AuditEventType.LLM_CALL, AuditEventType.TOOL_CALL],
        user_id="user-1",
        model="gpt-4",
        provider="openai",
        status="success",
        limit=10,
        offset=2,
    )

    result = await store.query(query)

    assert result[0].event_id == "evt-1"
    assert result[0].metadata == {"safe": 1}
    sql, params = db.execute_query.await_args.args
    assert "WHERE" in sql
    assert "event_type IN (?, ?)" in sql
    assert params[-2:] == [10, 2]


@pytest.mark.asyncio
async def test_aggregate_returns_totals_and_group_counts() -> None:
    db = _Database()
    db.execute_query.side_effect = [
        SimpleNamespace(
            rows=[
                {
                    "total_events": 3,
                    "total_spend": 0.3,
                    "total_tokens": 30,
                    "denied_count": 1,
                }
            ]
        ),
        SimpleNamespace(rows=[{"grp": "gpt-4", "cnt": 2}]),
        SimpleNamespace(rows=[{"grp": "user-1", "cnt": 3}]),
        SimpleNamespace(rows=[{"grp": "llm_call", "cnt": 3}]),
    ]
    store = DatabaseAuditStore(db)

    summary = await store.aggregate(AuditQuery(status="success"))

    assert summary.total_events == 3
    assert summary.total_spend == 0.3
    assert summary.total_tokens == 30
    assert summary.denied_count == 1
    assert summary.by_model == {"gpt-4": 2}
    assert summary.by_user == {"user-1": 3}
    assert summary.by_event_type == {"llm_call": 3}
    assert db.execute_query.await_count == 4


def test_row_to_event_invalid_metadata_falls_back_to_empty_dict() -> None:
    event = DatabaseAuditStore._row_to_event(
        {
            "event_id": "evt-2",
            "event_type": "llm_call",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "metadata": "not-json",
        }
    )
    assert event.metadata == {}
