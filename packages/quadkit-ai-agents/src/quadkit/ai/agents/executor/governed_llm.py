"""Governance-wrapped LLM client — the mid-loop budget gate (plan 05 §4 d2).

The executor's pre-strategy governance check sees only the request as a
whole.  Exit-gate A2 item 3 needs a breach to stop the loop *before the
next model call*: every ``complete`` the strategy makes goes through this
wrapper, which re-consults governance each time and raises the typed
:class:`~quadkit.ai.agents.exceptions.BudgetExceededError` when denied.

Two checks per call, both from ``AIGovernanceProtocol``:

* ``check_request`` — policy, model access and rate limits (its RPM
  counter makes this a real per-call gate);
* ``check_budget`` — persisted monthly spend plus this run's accumulated
  estimate so far, so a run that crosses the budget is denied before it
  spends more.

Per-call cost comes from the executor's cost estimator over
``Completion.usage``; the run-level ``track_cost`` at the end of
``run()`` remains the only place spend is persisted, so nothing is
counted twice.  Strategies must let this error propagate — their
LLM-call helpers re-raise it ahead of the generic
degrade-the-LLM handler — and the executor maps it to
``Err(BudgetExceededError)``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from quadkit.ai.agents.exceptions import BudgetExceededError
from quadkit.logging import get_logger

logger = get_logger(__name__)

#: Optional observability hook: called with the denial reason.
DenialHook = Callable[[str], Awaitable[None]]

__all__ = ["DenialHook", "GovernedLLMClient"]


def _decision_allowed(decision: Any) -> bool:
    """Unwrap ``bool`` or ``GovernanceDecision`` into a plain ``bool``."""
    return bool(getattr(decision, "allowed", decision))


class GovernedLLMClient:
    """Delegating LLM client that re-checks governance on every ``complete``."""

    def __init__(
        self,
        inner: Any,
        governance: Any,
        *,
        user_id: str | None = None,
        cost_estimator: Any | None = None,
        on_denied: DenialHook | None = None,
    ) -> None:
        """Wrap *inner* with per-call governance checks.

        Args:
            inner: The real LLM client (``LLMClientProtocol``).
            governance: ``AIGovernanceProtocol`` implementation.
            user_id: Per-user identity for governance checks.
            cost_estimator: Optional ``CostEstimatorProtocol``; when present
                and the completion carries ``usage``, each call's cost is
                accumulated for the within-run budget check.
            on_denied: Async hook invoked with the denial reason before the
                error is raised (metrics / events).
        """
        self._inner = inner
        self._governance = governance
        self._user_id = user_id
        self._cost_estimator = cost_estimator
        self._on_denied = on_denied
        self._run_cost = 0.0
        self._denials = 0

    def __getattr__(self, name: str) -> Any:
        """Delegate every attribute the strategies read to the real client."""
        return getattr(self._inner, name)

    @property
    def run_cost(self) -> float:
        """Estimated spend accumulated within this run (never persisted)."""
        return self._run_cost

    @property
    def denials(self) -> int:
        """How many mid-loop denials this wrapper raised."""
        return self._denials

    async def _deny(self, reason: str) -> BudgetExceededError:
        self._denials += 1
        logger.warning("governance_mid_loop_denied", reason=reason)
        if self._on_denied is not None:
            await self._on_denied(reason)
        return BudgetExceededError(reason)

    async def complete(self, messages: Any, **kwargs: Any) -> Any:
        """Run one model call under governance, or raise the typed breach."""
        model = getattr(self._inner, "model", "unknown")
        provider = getattr(self._inner, "provider", "unknown")

        try:
            decision = await self._governance.check_request(
                model=model,
                provider=provider,
                user_id=self._user_id,
            )
        except Exception as exc:  # noqa: BLE001 — governance check is best-effort
            logger.warning(
                "governance_mid_loop_check_failed",
                error_type=type(exc).__name__,
            )
            decision = True
        if not _decision_allowed(decision):
            reason = (
                str(getattr(decision, "reason", "") or "").strip()
                or "Agent request denied by governance policy"
            )
            raise await self._deny(reason)

        check_budget = getattr(self._governance, "check_budget", None)
        if check_budget is not None:
            try:
                budget_ok = await check_budget(self._run_cost, user_id=self._user_id)
            except Exception as exc:  # noqa: BLE001 — best-effort, like above
                logger.warning(
                    "governance_mid_loop_budget_check_failed",
                    error_type=type(exc).__name__,
                )
                budget_ok = True
            if not budget_ok:
                raise await self._deny(
                    "Monthly budget exhausted before the next model call"
                )

        response = await self._inner.complete(messages, **kwargs)
        self._accumulate(response, model=model, provider=provider)
        return response

    def _accumulate(self, response: Any, *, model: str, provider: str) -> None:
        """Add this call's estimated cost to the within-run total."""
        if self._cost_estimator is None:
            return
        completion = response
        if hasattr(response, "is_ok"):
            if not response.is_ok():
                return
            completion = response.unwrap()
        usage = getattr(completion, "usage", None)
        if not usage:
            return
        try:
            total = int(usage.get("total_tokens") or 0)
            if total <= 0:
                return
            cost = self._cost_estimator.estimate_cost(
                model=model,
                total_tokens=total,
                provider=provider,
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
            )
        except Exception as exc:  # noqa: BLE001 — estimation is best-effort
            logger.warning(
                "governance_cost_accumulation_failed",
                error_type=type(exc).__name__,
            )
            return
        self._run_cost += float(cost or 0.0)
