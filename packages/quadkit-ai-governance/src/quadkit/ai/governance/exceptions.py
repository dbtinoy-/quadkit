"""Exception hierarchy for AI Governance."""

from __future__ import annotations

from quadkit.contracts.ai.governance import (
    BudgetExceededError,
    GovernanceError,
    ResourceExhaustedError,
)


class RateLimitExceededError(GovernanceError):
    """Raised when RPM or TPM limits are exceeded.

    Attributes:
        limit: Configured limit value.
        current: Current counter value.
        limit_type: Type of limit exceeded (``"rpm"`` or ``"tpm"``).
    """

    _code: str = "QK_ERR_GOV_006"

    def __init__(
        self,
        limit: int,
        current: int,
        limit_type: str = "rpm",
        user_id: str | None = None,
    ) -> None:
        self.limit = limit
        self.current = current
        self.limit_type = limit_type
        self.user_id = user_id
        super().__init__(f"{limit_type.upper()} limit exceeded: {current}/{limit}")


class ModelAccessDeniedError(GovernanceError):
    """Raised when a user is denied access to a model by policy.

    Attributes:
        model: Model identifier that was denied.
        reason: Why access was denied (``"restricted"``, ``"not_in_allowlist"``,
                ``"in_denylist"``).
    """

    _code: str = "QK_ERR_GOV_007"

    def __init__(
        self,
        model: str,
        reason: str,
        user_id: str | None = None,
    ) -> None:
        self.model = model
        self.reason = reason
        self.user_id = user_id
        super().__init__("Model access denied")


class GovernancePersistenceError(GovernanceError):
    """Raised when a governance persistence backend is unavailable.

    Raised by
    :class:`~quadkit.ai.governance.persistence.RedisGovernancePersistence`
    when the cache backend reports failure (an ``Err`` result).  The
    :class:`~quadkit.ai.governance.manager.AIGovernanceManager` catches this at
    the policy boundary and applies the configured fail-open / fail-closed
    decision instead of letting a fabricated value inform the allow/deny
    verdict.
    """

    _code: str = "QK_ERR_GOV_008"


__all__ = [
    "BudgetExceededError",
    "GovernanceError",
    "GovernancePersistenceError",
    "ModelAccessDeniedError",
    "RateLimitExceededError",
    "ResourceExhaustedError",
]
