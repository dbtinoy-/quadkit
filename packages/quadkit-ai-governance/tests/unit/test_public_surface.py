"""Tests for the package's lazy public API surface."""

from __future__ import annotations

import pytest

from quadkit.ai import governance
from quadkit.ai.governance.events import PolicyEvaluatedEvent
from quadkit.ai.governance.protocols import (
    AIAuditStoreProtocol,
    AIGovernanceProtocol,
    CostTrackingProtocol,
)


def test_lazy_surface_exposes_events_protocols_and_directory() -> None:
    event = PolicyEvaluatedEvent(policy_id="policy-1", decision="allow")

    assert event.policy_id == "policy-1"
    assert event.decision == "allow"
    assert governance.PolicyEvaluatedEvent is PolicyEvaluatedEvent
    assert governance.AIAuditStoreProtocol is AIAuditStoreProtocol
    assert governance.AIGovernanceProtocol is AIGovernanceProtocol
    assert governance.CostTrackingProtocol is CostTrackingProtocol
    assert "PolicyEvaluatedEvent" in dir(governance)


def test_unknown_lazy_attribute_raises_attribute_error() -> None:
    missing_name = "not_a_governance_symbol"
    with pytest.raises(AttributeError, match=missing_name):
        _missing = getattr(governance, missing_name)
