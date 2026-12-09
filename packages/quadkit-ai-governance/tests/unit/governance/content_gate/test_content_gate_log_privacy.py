"""Privacy regressions for content-gate structured logging."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import quadkit.ai.governance.content_gate.gates as gates_module
from quadkit.ai.governance.content_gate.gates import CompositeGate
from quadkit.ai.governance.content_gate.models import (
    PolicyDecision,
    PolicyOutcome,
    PolicyRequest,
)
import quadkit.ai.governance.content_gate.service as service_module
from quadkit.ai.governance.content_gate.service import ContentPolicyService


class _PrivateReasonGate:
    def __init__(self, reason: str) -> None:
        self._decision = PolicyDecision(outcome=PolicyOutcome.DENY, reason=reason)

    async def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        return self._decision


@pytest.mark.asyncio
async def test_content_gate_logs_omit_principal_content_and_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_reason = "PRIVATE_POLICY_REASON_SENTINEL /srv/private/policy"
    private_content_type = "PRIVATE_CONTENT_TYPE_SENTINEL /srv/private/content"
    private_metadata = "PRIVATE_METADATA_SENTINEL"
    logger = MagicMock()
    monkeypatch.setattr(gates_module, "logger", logger)
    monkeypatch.setattr(service_module, "logger", logger)

    request = PolicyRequest(
        principal_id="PRIVATE_USER_ID_SENTINEL",
        content_type=private_content_type,
        content_metadata={"source": private_metadata},
    )
    service = ContentPolicyService(
        gate=CompositeGate([_PrivateReasonGate(private_reason)])
    )

    decision = await service.evaluate(request)

    assert decision.reason == private_reason
    logged = repr(logger.mock_calls)
    assert "content_gate_composite_evaluated" in logged
    assert "content_policy_evaluated" in logged
    assert "reason_present=True" in logged
    for private_value in (
        private_reason,
        private_content_type,
        private_metadata,
        "PRIVATE_USER_ID_SENTINEL",
        "/srv/private/policy",
        "/srv/private/content",
    ):
        assert private_value not in logged
