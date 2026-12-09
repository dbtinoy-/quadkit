"""Mid-loop budget gate tests (plan 05 §4 d2 / exit-gate A2 item 3)."""

from __future__ import annotations

from _test_executor_support import MockAgent
import pytest

from quadkit.ai.agents.exceptions import BudgetExceededError
from quadkit.ai.agents.executor.governed_llm import GovernedLLMClient
from quadkit.ai.agents.strategies.base import AbstractStrategy
from quadkit.contracts.ai.governance import GovernanceDecision
from quadkit.contracts.ai.llm import CostEstimatorProtocol
from quadkit.contracts.core.result import Ok, Result


class _UsageCompletion:
    """Completion-shaped object with usage, as the real client returns."""

    def __init__(self, text: str, usage: dict[str, int] | None) -> None:
        self.text = text
        self.usage = usage or {}


class _OkResult:
    """Result-shaped wrapper (MockLLM returns _Ok(_Completion))."""

    def __init__(self, completion: _UsageCompletion) -> None:
        self._completion = completion

    def is_ok(self) -> bool:
        return True

    def unwrap(self) -> _UsageCompletion:
        return self._completion


class _RecordingInner:
    """Stands in for LLMClientProtocol; records complete() calls."""

    model = "test-model"
    provider = "test_provider"

    def __init__(self, usage: dict[str, int] | None = None) -> None:
        self.calls = 0
        self._usage = usage

    async def complete(self, messages, **kwargs):  # noqa: ANN001, ANN201
        self.calls += 1
        return _OkResult(_UsageCompletion(f"reply-{self.calls}", self._usage))


class _PolicyDenyingGovernance:
    """check_request denies everything; check_budget never consulted."""

    def __init__(self) -> None:
        self.request_calls = 0
        self.budget_calls = 0

    async def check_request(self, *, model, provider, user_id):  # noqa: ANN001
        self.request_calls += 1
        return GovernanceDecision(allowed=False, reason="model not allowed")

    async def check_budget(self, cost, *, user_id):  # noqa: ANN001
        self.budget_calls += 1
        return True


class _BudgetGovernance:
    """Allows requests; denies once within-run spend reaches the cap."""

    CAP = 0.10

    def __init__(self, estimator: CostEstimatorProtocol) -> None:
        self._estimator = estimator
        self.budget_calls = 0

    async def check_request(self, *, model, provider, user_id):  # noqa: ANN001
        return GovernanceDecision(allowed=True)

    async def check_budget(self, cost, *, user_id):  # noqa: ANN001
        self.budget_calls += 1
        return cost < self.CAP


class _FlatEstimator(CostEstimatorProtocol):
    """Fixed per-call cost."""

    def __init__(self, per_call: float) -> None:
        self._per_call = per_call

    def estimate_cost(
        self,
        *,
        model: str,
        total_tokens: int,
        provider: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> float:
        return self._per_call


class _BoolGovernance:
    """MockGovernance-shaped: plain-bool returns, no check_budget."""

    def __init__(self, allowed: bool) -> None:
        self._allowed = allowed

    async def check_request(self, *, model, provider, user_id):  # noqa: ANN001
        return self._allowed


class _FirstCallOnlyPolicy:
    """Allows the pre-strategy check (call 1), denies the mid-loop call."""

    def __init__(self) -> None:
        self.calls = 0

    async def check_request(self, *, model, provider, user_id):  # noqa: ANN001
        self.calls += 1
        if self.calls == 1:
            return GovernanceDecision(allowed=True)
        return GovernanceDecision(allowed=False, reason="budget window closed")


class _ObservingStrategy(AbstractStrategy):
    """Calls llm.complete once per execute; records what came back."""

    def __init__(self) -> None:
        super().__init__("observing")
        self.outcome: str = ""
        self.error: BaseException | None = None

    async def execute(self, **kwargs) -> Result:  # type: ignore[override]
        llm = kwargs["llm"]
        # Mirrors the real strategies: a mid-loop breach propagates out.
        await llm.complete([{"role": "user", "content": "hi"}])
        self.outcome = "completed"
        return Ok(
            AgentResponse(
                content="ok",
                steps=1,
                total_tokens=10,
                tool_call_count=0,
                duration_ms=1.0,
            )
        )


# --------------------------------------------------------------------------- #
# Wrapper-level tests
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_policy_denial_raises_typed_error_before_inner_call() -> None:
    inner = _RecordingInner()
    denied_reasons: list[str] = []

    async def _on_denied(reason: str) -> None:
        denied_reasons.append(reason)

    governed = GovernedLLMClient(
        inner,
        _PolicyDenyingGovernance(),
        user_id="user-1",
        on_denied=_on_denied,
    )

    with pytest.raises(BudgetExceededError, match="model not allowed"):
        await governed.complete([{"role": "user", "content": "hi"}])

    assert inner.calls == 0  # denied before the model was ever called
    assert denied_reasons == ["model not allowed"]
    assert governed.denials == 1


@pytest.mark.asyncio
async def test_within_run_spend_stops_before_next_call() -> None:
    estimator = _FlatEstimator(0.06)  # 2 calls = 0.12 >= 0.10 cap
    governance = _BudgetGovernance(estimator)
    inner = _RecordingInner(
        usage={"total_tokens": 100, "prompt_tokens": 60, "completion_tokens": 40}
    )
    governed = GovernedLLMClient(inner, governance, cost_estimator=estimator)

    await governed.complete([{"role": "user", "content": "1"}])
    await governed.complete([{"role": "user", "content": "2"}])
    assert inner.calls == 2

    with pytest.raises(BudgetExceededError, match=r"(?i)budget"):
        await governed.complete([{"role": "user", "content": "3"}])

    assert inner.calls == 2  # third call never reached the model
    assert governance.budget_calls == 3


@pytest.mark.asyncio
async def test_plain_bool_governance_without_check_budget_passes_through() -> None:
    """MockGovernance-shaped fakes (plain bool, no check_budget) still gate."""
    inner = _RecordingInner()
    governed = GovernedLLMClient(inner, _BoolGovernance(allowed=True))

    result = await governed.complete([{"role": "user", "content": "hi"}])
    assert inner.calls == 1
    assert result.is_ok()

    denied = GovernedLLMClient(inner, _BoolGovernance(allowed=False))
    with pytest.raises(BudgetExceededError):
        await denied.complete([{"role": "user", "content": "hi"}])
    assert inner.calls == 1  # denied one never called the model


@pytest.mark.asyncio
async def test_delegates_client_attributes() -> None:
    inner = _RecordingInner()
    governed = GovernedLLMClient(inner, _BoolGovernance(allowed=True))
    assert governed.model == "test-model"
    assert governed.provider == "test_provider"


# --------------------------------------------------------------------------- #
# Executor-level propagation (Err(BudgetExceededError) — exit gate 3)
# --------------------------------------------------------------------------- #


def _executor_with(governance) -> AgentExecutorImpl:  # noqa: ANN001
    from quadkit.ai.agents.executor.executor import AgentExecutorImpl, AgentSafetyInfra

    return AgentExecutorImpl(
        llm=_RecordingInner(),
        safety=AgentSafetyInfra(governance=governance),
    )


@pytest.mark.asyncio
async def test_executor_run_maps_mid_loop_policy_denial_to_typed_err() -> None:
    """Pre-check passes; the wrapper's first mid-loop check denies → typed Err."""
    executor = _executor_with(_FirstCallOnlyPolicy())
    agent = MockAgent(name="gate-check", tools=[])
    agent.strategy = _ObservingStrategy()

    result = await executor.run(agent=agent, message="hello", user_id="user-9")

    assert result.is_err()
    assert isinstance(result.unwrap_err(), BudgetExceededError)


@pytest.mark.asyncio
async def test_executor_run_maps_budget_breach_to_typed_err() -> None:
    """check_budget denies immediately → typed Err, model never called."""
    executor = _executor_with(_DenyingRunGovernance())
    agent = MockAgent(name="gate-check-2", tools=[])
    agent.strategy = _ObservingStrategy()

    result = await executor.run(agent=agent, message="hello")

    assert result.is_err()
    assert isinstance(result.unwrap_err(), BudgetExceededError)


class _DenyingRunGovernance:
    """check_request allows; check_budget denies immediately (pre-spend)."""

    async def check_request(self, *, model, provider, user_id):  # noqa: ANN001
        return GovernanceDecision(allowed=True)

    async def check_budget(self, cost, *, user_id):  # noqa: ANN001
        return False


@pytest.mark.asyncio
async def test_react_strategy_propagates_typed_breach() -> None:
    """ReAct's LLM helper re-raises instead of degrading to None."""
    from quadkit.ai.agents.strategies.react import ReActStrategy

    strategy = ReActStrategy()
    # The breach propagates out of execute() (the executor's
    # except BudgetExceededError maps it to the typed Err).
    with pytest.raises(BudgetExceededError):
        await strategy.execute(
            message="hi",
            tools=[],
            history=[],
            llm=GovernedLLMClient(
                _RecordingInner(),
                _PolicyDenyingGovernance(),
                user_id="user-1",
            ),
            system_prompt="sys",
        )
