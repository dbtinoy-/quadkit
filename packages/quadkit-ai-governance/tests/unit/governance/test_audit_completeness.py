"""Regression tests: governance decisions emit audit events on allow/deny."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.governance.services.manager import AIGovernanceManager


@pytest.fixture
def make_config() -> MagicMock:
    cfg = MagicMock()
    cfg.restricted_models = []
    cfg.rpm_limit = None
    cfg.enforce_budget = True
    cfg.monthly_budget = 100.0
    cfg.soft_limit_pct = None
    cfg.model_allowlist = {}
    cfg.model_denylist = {}
    cfg.fail_open_on_persistence_error = False
    return cfg


async def _drain_background(mgr: AIGovernanceManager) -> None:
    if mgr._background_tasks:
        await asyncio.gather(*list(mgr._background_tasks), return_exceptions=True)


@pytest.mark.asyncio
async def test_check_request_allowed_emits_audit(make_config: MagicMock) -> None:
    audit_store = MagicMock()
    audit_store.record = AsyncMock()
    mgr = AIGovernanceManager(config=make_config, audit_store=audit_store)

    allowed = await mgr.check_request("gpt-4o", "openai", user_id="u1")

    assert allowed is True
    await _drain_background(mgr)
    audit_store.record.assert_awaited()
    statuses = [c.args[0].status for c in audit_store.record.await_args_list]
    assert (
        "success" in statuses
        or "allowed" in statuses
        or any(c.args[0].status != "denied" for c in audit_store.record.await_args_list)
    )


@pytest.mark.asyncio
async def test_check_request_denied_emits_audit(make_config: MagicMock) -> None:
    audit_store = MagicMock()
    audit_store.record = AsyncMock()
    make_config.restricted_models = ["gpt-4o"]
    mgr = AIGovernanceManager(config=make_config, audit_store=audit_store)

    allowed = await mgr.check_request("gpt-4o", "openai", user_id="u1")

    assert allowed is False
    await _drain_background(mgr)
    audit_store.record.assert_awaited()
    assert any(c.args[0].status == "denied" for c in audit_store.record.await_args_list)


@pytest.mark.asyncio
async def test_check_request_budget_denied_emits_audit(make_config: MagicMock) -> None:
    audit_store = MagicMock()
    audit_store.record = AsyncMock()
    make_config.monthly_budget = 1.0
    mgr = AIGovernanceManager(config=make_config, audit_store=audit_store)
    # Exhaust budget
    await mgr.track_cost(2.0, "gpt-4o", user_id="u1")
    await _drain_background(mgr)
    audit_store.record.reset_mock()

    allowed = await mgr.check_budget(0.5, user_id="u1")

    assert allowed is False
    await _drain_background(mgr)
    assert any(c.args[0].status == "denied" for c in audit_store.record.await_args_list)
