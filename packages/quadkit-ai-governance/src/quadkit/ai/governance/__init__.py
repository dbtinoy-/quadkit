"""AI Governance sub-package."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

try:
    __version__ = version("quadkit-ai-governance")
except PackageNotFoundError:
    __version__ = "0.0.0"

if TYPE_CHECKING:
    from quadkit.ai.governance.audit import (
        AIAuditEvent,
        AIAuditStore,
        AuditEventType,
        AuditQuery,
        AuditSummary,
        InMemoryAuditStore,
    )
    from quadkit.ai.governance.config import GovernanceConfig
    from quadkit.ai.governance.content_gate import (
        AlwaysAllowGate,
        CompositeGate,
        ContentPolicyGateProtocol,
        ContentPolicyService,
        PolicyDecision,
        PolicyObserverProtocol,
        PolicyOutcome,
        PolicyRequest,
    )
    from quadkit.ai.governance.di.provider import GovernanceProvider
    from quadkit.ai.governance.exceptions import (
        BudgetExceededError,
        GovernanceError,
        ModelAccessDeniedError,
        RateLimitExceededError,
        ResourceExhaustedError,
    )
    from quadkit.ai.governance.hooks import (
        GovernanceAuditRecordedHook,
        GovernancePersistenceWrittenHook,
        GovernancePolicyEvaluatedHook,
    )
    from quadkit.ai.governance.module import GovernanceModule
    from quadkit.ai.governance.persistence import (
        GovernancePersistence,
        InMemoryGovernancePersistence,
        RedisGovernancePersistence,
    )
    from quadkit.ai.governance.resource.reconciliation import (
        GaugeReconciliationCallback,
        GaugeReconciliationWorker,
    )
    from quadkit.ai.governance.resource.registry import (
        ResourceUnitRegistry,
    )
    from quadkit.ai.governance.resource.tracker import (
        ResourceUnitTracker,
    )
    from quadkit.ai.governance.services.manager import AIGovernanceManager

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    # --- Content Gate ---
    "AlwaysAllowGate": (
        "quadkit.ai.governance.content_gate",
        "AlwaysAllowGate",
    ),
    "CompositeGate": (
        "quadkit.ai.governance.content_gate",
        "CompositeGate",
    ),
    "ContentPolicyGateProtocol": (
        "quadkit.ai.governance.content_gate",
        "ContentPolicyGateProtocol",
    ),
    "ContentPolicyService": (
        "quadkit.ai.governance.content_gate",
        "ContentPolicyService",
    ),
    "PolicyDecision": (
        "quadkit.ai.governance.content_gate",
        "PolicyDecision",
    ),
    "PolicyObserverProtocol": (
        "quadkit.ai.governance.content_gate",
        "PolicyObserverProtocol",
    ),
    "PolicyOutcome": (
        "quadkit.ai.governance.content_gate",
        "PolicyOutcome",
    ),
    "PolicyRequest": (
        "quadkit.ai.governance.content_gate",
        "PolicyRequest",
    ),
    # --- Audit ---
    "AIAuditEvent": ("quadkit.ai.governance.audit", "AIAuditEvent"),
    "AIAuditStore": ("quadkit.ai.governance.audit", "AIAuditStore"),
    "AuditEventType": ("quadkit.ai.governance.audit", "AuditEventType"),
    "AuditQuery": ("quadkit.ai.governance.audit", "AuditQuery"),
    "AuditSummary": ("quadkit.ai.governance.audit", "AuditSummary"),
    "InMemoryAuditStore": ("quadkit.ai.governance.audit", "InMemoryAuditStore"),
    # --- Config ---
    "GovernanceConfig": ("quadkit.ai.governance.config", "GovernanceConfig"),
    # --- DI ---
    "GovernanceProvider": ("quadkit.ai.governance.di.provider", "GovernanceProvider"),
    "GovernanceModule": ("quadkit.ai.governance.module", "GovernanceModule"),
    # --- Exceptions ---
    "GovernanceError": ("quadkit.ai.governance.exceptions", "GovernanceError"),
    "BudgetExceededError": ("quadkit.ai.governance.exceptions", "BudgetExceededError"),
    "ModelAccessDeniedError": (
        "quadkit.ai.governance.exceptions",
        "ModelAccessDeniedError",
    ),
    "RateLimitExceededError": (
        "quadkit.ai.governance.exceptions",
        "RateLimitExceededError",
    ),
    # --- Hooks ---
    "GovernanceAuditRecordedHook": (
        "quadkit.ai.governance.hooks",
        "GovernanceAuditRecordedHook",
    ),
    "GovernancePersistenceWrittenHook": (
        "quadkit.ai.governance.hooks",
        "GovernancePersistenceWrittenHook",
    ),
    "GovernancePolicyEvaluatedHook": (
        "quadkit.ai.governance.hooks",
        "GovernancePolicyEvaluatedHook",
    ),
    # --- Persistence ---
    "GovernancePersistence": (
        "quadkit.ai.governance.persistence",
        "GovernancePersistence",
    ),
    "InMemoryGovernancePersistence": (
        "quadkit.ai.governance.persistence",
        "InMemoryGovernancePersistence",
    ),
    "RedisGovernancePersistence": (
        "quadkit.ai.governance.persistence",
        "RedisGovernancePersistence",
    ),
    # --- Resource ---
    "ResourceExhaustedError": (
        "quadkit.ai.governance.exceptions",
        "ResourceExhaustedError",
    ),
    "ResourceUnitRegistry": (
        "quadkit.ai.governance.resource.registry",
        "ResourceUnitRegistry",
    ),
    "ResourceUnitTracker": (
        "quadkit.ai.governance.resource.tracker",
        "ResourceUnitTracker",
    ),
    "GaugeReconciliationCallback": (
        "quadkit.ai.governance.resource.reconciliation",
        "GaugeReconciliationCallback",
    ),
    "GaugeReconciliationWorker": (
        "quadkit.ai.governance.resource.reconciliation",
        "GaugeReconciliationWorker",
    ),
    # --- Services ---
    "AIGovernanceManager": (
        "quadkit.ai.governance.services.manager",
        "AIGovernanceManager",
    ),
    # --- Protocols ---
    "AIAuditStoreProtocol": (
        "quadkit.ai.governance.protocols",
        "AIAuditStoreProtocol",
    ),
    "AIGovernanceProtocol": (
        "quadkit.ai.governance.protocols",
        "AIGovernanceProtocol",
    ),
    "CostTrackingProtocol": (
        "quadkit.ai.governance.protocols",
        "CostTrackingProtocol",
    ),
    # --- Events ---
    "PolicyEvaluatedEvent": ("quadkit.ai.governance.events", "PolicyEvaluatedEvent"),
}


def __getattr__(name: str) -> Any:
    """Lazy-load symbols on first access."""
    if name in _LAZY_IMPORTS:
        import importlib

        module_path, attr_name = _LAZY_IMPORTS[name]
        module = importlib.import_module(module_path)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Enumerate available attributes for IDE support."""
    return sorted(set(__all__) | set(_LAZY_IMPORTS.keys()))


__all__ = [
    "AIAuditEvent",
    "AIAuditStore",
    "AIAuditStoreProtocol",
    "AIGovernanceManager",
    "AIGovernanceProtocol",
    "AlwaysAllowGate",
    "AuditEventType",
    "AuditQuery",
    "AuditSummary",
    "BudgetExceededError",
    "CompositeGate",
    "ContentPolicyGateProtocol",
    "ContentPolicyService",
    "CostTrackingProtocol",
    "GaugeReconciliationCallback",
    "GaugeReconciliationWorker",
    "GovernanceAuditRecordedHook",
    "GovernanceConfig",
    "GovernanceError",
    "GovernanceModule",
    "GovernancePersistence",
    "GovernancePersistenceWrittenHook",
    "GovernancePolicyEvaluatedHook",
    "GovernanceProvider",
    "InMemoryAuditStore",
    "InMemoryGovernancePersistence",
    "ModelAccessDeniedError",
    "PolicyDecision",
    "PolicyEvaluatedEvent",
    "PolicyObserverProtocol",
    "PolicyOutcome",
    "PolicyRequest",
    "RateLimitExceededError",
    "RedisGovernancePersistence",
    "ResourceExhaustedError",
    "ResourceUnitRegistry",
    "ResourceUnitTracker",
]
