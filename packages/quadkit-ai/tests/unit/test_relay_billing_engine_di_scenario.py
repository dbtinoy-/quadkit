"""Scenario tests: governance relay billing engine + DI lifecycle.

Covers the governance relay billing cluster:

- ``PriceSnapshot`` / ``RelayPricingEngine`` — per-dimension charge
  computation, validation, per-dimension scale/rounding overrides, and
  the fail-closed safety errors (unknown price, negative usage,
  overflow, expression errors).
- ``NoopRelayBilling`` — the billing-disabled admission policy
  (zero-cost reservations and records, scope fallback).
- ``RelayBillingHooks`` — the event-emitting wrapper: delegation,
  latency measurement, redacted audit events (status mapping), and
  budget tracker feed, all on tracked background tasks.
- ``register_relay_billing`` / ``boot_relay_billing`` — the
  register/boot DI lifecycle over a fake container (disabled, missing
  dependency, cost-estimator fallback, and full boot paths).

All collaborators are fake; nothing touches a database, event bus, or
network.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from quadkit.ai.governance import GovernanceConfig
from quadkit.ai.governance.relay_billing.di import (
    NoopRelayBilling,
    RelayBillingHooks,
    boot_relay_billing,
    register_relay_billing,
)
from quadkit.ai.governance.relay_billing.pricing.engine import (
    BREAKDOWN_FIELDS,
    PriceSnapshot,
    RelayPricingEngine,
)
from quadkit.ai.governance.relay_billing.reservations import (
    RelayReservationManager,
)
from quadkit.ai.governance.relay_billing.service import RelayBillingService
from quadkit.contracts.ai.governance import (
    AIAuditEvent,
    AIAuditStoreProtocol,
    RelayBillingProtocol,
    RelayChargeBreakdown,
    RelayPriceEstimatorProtocol,
    RelayUsageRecord,
    RelayUsageReservation,
    RelayUsageScope,
)
from quadkit.contracts.ai.llm import CostEstimatorProtocol
from quadkit.contracts.ai.relay import RelayConvertResult, RelayLoss, RelayUsage
from quadkit.contracts.core.result import Err, Ok, Result
from quadkit.contracts.data import DatabaseProviderProtocol
from quadkit.contracts.events import EventBusProtocol

SCOPE = RelayUsageScope(
    tenant_id="t-1",
    account_id="a-1",
    user_id="u-1",
    model="gpt-5",
    provider="openai",
    channel="us-east",
)


def _snapshot(**overrides: str) -> PriceSnapshot:
    """Build a snapshot with per-1M style expressions for *overrides*."""
    base = {
        "prompt": "prompt_tokens * 0.000001",
        "cached_prompt": "cache_read_tokens * 0.0000005",
        "completion": "completion_tokens * 0.000002",
        "reasoning": "reasoning_tokens * 0.000001",
        "audio_input": "audio_input_tokens * 0.000001",
        "audio_output": "audio_output_tokens * 0.000002",
        "image": "image_tokens * 0.001",
    }
    base.update(overrides)
    return PriceSnapshot(expressions=base)


def _usage(**kwargs: int) -> RelayUsage:
    return RelayUsage(
        prompt_tokens=kwargs.pop("prompt", 1_000_000),
        cache_read_tokens=kwargs.pop("cached", 500_000),
        completion_tokens=kwargs.pop("completion", 250_000),
        reasoning_tokens=kwargs.pop("reasoning", 100_000),
        audio_input_tokens=kwargs.pop("audio_in", 10_000),
        audio_output_tokens=kwargs.pop("audio_out", 5_000),
        image_tokens=kwargs.pop("image", 1_000),
        **kwargs,
    )


def _provider(snapshot: PriceSnapshot | None):
    def _resolve(model: str, provider: str, channel: str):
        del provider, channel
        return snapshot if model == "gpt-5" else None

    return _resolve


def _engine(
    snapshot: PriceSnapshot | None = None,
    **kwargs: object,
) -> RelayPricingEngine:
    return RelayPricingEngine(
        _provider(snapshot),
        **kwargs,  # type: ignore[arg-type]
    )


def _reservation(request_id: str = "req-1") -> RelayUsageReservation:
    return RelayUsageReservation(
        reservation_id=f"noop:{request_id}",
        request_id=request_id,
        estimated_tokens=0,
        estimated_charge=Decimal(0),
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )


def _convert_result(
    usage: RelayUsage | None = None,
    losses: tuple[RelayLoss, ...] = (),
) -> RelayConvertResult:
    return RelayConvertResult(
        value=None,
        source="upstream",
        target="ir",
        converter_id="conv-1",
        quality="lossless",
        usage=usage,
        losses=losses,
    )


class _RecordingEstimator(RelayPriceEstimatorProtocol):
    """Fake estimator returning a fixed total breakdown."""

    def __init__(self, total: Decimal = Decimal("1.25")) -> None:
        self.total = total
        self.calls: list[tuple[str, str, str]] = []

    def estimate_charge(
        self,
        model: str,
        usage: RelayUsage,
        *,
        provider: str = "",
        channel: str = "",
    ) -> Result[RelayChargeBreakdown, object]:
        self.calls.append((model, provider, channel))
        return Ok(
            RelayChargeBreakdown(
                prompt=self.total,
                cached_prompt=Decimal(0),
                completion=Decimal(0),
                reasoning=Decimal(0),
                audio_input=Decimal(0),
                audio_output=Decimal(0),
                image=Decimal(0),
                total=self.total,
            )
        )


class _RecordingAuditStore(AIAuditStoreProtocol):
    """Fake audit store capturing recorded events."""

    def __init__(self) -> None:
        self.events: list[AIAuditEvent] = []

    async def record(self, event: AIAuditEvent) -> None:
        self.events.append(event)


class _RecordingBudgetTracker:
    """Fake budget tracker capturing ``record_usage`` calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, float, str | None]] = []

    async def record_usage(
        self,
        model: str,
        tokens_used: int,
        cost: float,
        *,
        tenant_id: str | None = None,
    ) -> None:
        self.calls.append((model, tokens_used, cost, tenant_id))


class _RecordingDelegate:
    """Billing delegate recording lifecycle calls and returning fakes."""

    def __init__(self) -> None:
        self.pre: list[str] = []
        self.settles: list[tuple[str, str]] = []
        self.releases: list[str] = []
        self.fail_settle = False

    async def pre_consume(self, request_id, scope, payload):
        self.pre.append(request_id)
        return Ok(_reservation(request_id))

    async def settle(self, reservation, result, *, status):
        self.settles.append((reservation.reservation_id, status))
        if self.fail_settle:
            return Err("inner-failure")
        return Ok(_noop_record(reservation, result, status))

    async def release(self, reservation):
        self.releases.append(reservation.reservation_id)


def _noop_record(reservation, result, status):
    return RelayUsageRecord(
        request_id=reservation.request_id,
        attempt_id=reservation.reservation_id,
        scope=SCOPE,
        usage=result.usage or RelayUsage(),
        charge=Decimal("0.5"),
        currency="USD",
        status=status,
        converter_id=result.converter_id,
        loss_codes=tuple(loss.reason for loss in result.losses),
    )


class _FakeDatabase:
    """Structural fake for ``DatabaseProviderProtocol`` (no I/O)."""


class _FakeContainer:
    """Dict-backed container implementing the registrar + boot surface."""

    def __init__(self) -> None:
        self._store: dict[object, object] = {}
        self.binds: list[tuple[object, object]] = []

    def singleton(self, key, value):
        self._store[key] = value

    def transient(self, key, factory):
        self._store[key] = factory

    def bind(self, key, value):
        self.binds.append((key, value))
        self._store[key] = value

    def has(self, key) -> bool:
        return key in self._store

    async def resolve(self, key):
        return self._store[key]

    async def resolve_optional(self, key):
        return self._store.get(key)


def _full_boot_container() -> _FakeContainer:
    container = _FakeContainer()
    register_relay_billing(container, GovernanceConfig(enabled=True))
    container.singleton(DatabaseProviderProtocol, _FakeDatabase())
    container.singleton(RelayPriceEstimatorProtocol, _RecordingEstimator())
    return container


class TestPriceSnapshot:
    def test_unknown_dimension_rejected(self):
        with pytest.raises(ValueError, match="unknown price dimensions"):
            PriceSnapshot(expressions={"bogus": "prompt_tokens"})

    def test_empty_expression_rejected(self):
        with pytest.raises(ValueError, match="empty expression"):
            PriceSnapshot(expressions={"prompt": "   "})

    def test_invalid_syntax_rejected(self):
        with pytest.raises(ValueError, match="invalid expression"):
            PriceSnapshot(expressions={"prompt": "prompt_tokens + + 1"})

    def test_from_per_1m_builds_expressions(self):
        snapshot = PriceSnapshot.from_per_1m(
            {"prompt": Decimal("2.5"), "completion": Decimal("10")}
        )
        assert snapshot.expressions["prompt"] == "prompt_tokens * 0.0000025"
        assert snapshot.expressions["completion"] == (
            "completion_tokens * 0.00001"
        )
        assert snapshot.expressions["cached_prompt"] == "0"

    def test_from_per_1m_negative_price_rejected(self):
        with pytest.raises(ValueError, match="negative price"):
            PriceSnapshot.from_per_1m({"prompt": Decimal("-1")})

    def test_from_per_1m_unknown_dimension_rejected(self):
        with pytest.raises(ValueError, match="unknown price dimensions"):
            PriceSnapshot.from_per_1m({"bogus": Decimal("1")})


class TestPricingEngine:
    def test_all_dimensions_sum_into_total(self):
        engine = _engine(_snapshot())
        result = engine.estimate_charge("gpt-5", _usage(), provider="openai")
        assert result.is_ok()
        breakdown = result.unwrap()
        assert breakdown.prompt == Decimal("1")
        assert breakdown.cached_prompt == Decimal("0.25")
        assert breakdown.completion == Decimal("0.5")
        assert breakdown.reasoning == Decimal("0.1")
        assert breakdown.audio_input == Decimal("0.01")
        assert breakdown.audio_output == Decimal("0.01")
        assert breakdown.image == Decimal("1")
        assert breakdown.total == Decimal("2.87")

    def test_unknown_model_fails_closed(self):
        engine = _engine(_snapshot())
        result = engine.estimate_charge("no-such-model", _usage())
        assert result.is_err()
        error = result.unwrap_err()
        assert error.code == "unknown_price"

    def test_negative_usage_fails_closed(self):
        engine = _engine(_snapshot())
        result = engine.estimate_charge(
            "gpt-5", _usage(prompt=-1), provider="openai"
        )
        assert result.is_err()
        assert result.unwrap_err().code == "invalid_usage"

    def test_dimension_not_configured_is_zero_but_present(self):
        engine = _engine(PriceSnapshot(expressions={"prompt": "prompt_tokens"}))
        result = engine.estimate_charge("gpt-5", _usage(prompt=3))
        breakdown = result.unwrap()
        assert breakdown.prompt == Decimal("3")
        assert breakdown.completion == Decimal(0)
        assert set(BREAKDOWN_FIELDS) == set(
            {
                "prompt",
                "cached_prompt",
                "completion",
                "reasoning",
                "audio_input",
                "audio_output",
                "image",
            }
        )

    def test_dimension_scale_override(self):
        # 0.05 at scale 10 is 0.05; overridden to scale 1 it rounds to 0.1.
        engine = _engine(
            PriceSnapshot(expressions={"prompt": "prompt_tokens * 0.05"}),
            dimension_scales={"prompt": 1},
        )
        breakdown = engine.estimate_charge("gpt-5", _usage(prompt=1)).unwrap()
        assert breakdown.prompt == Decimal("0.1")

    def test_dimension_rounding_override(self):
        # 0.005 at scale 2: HALF_UP -> 0.01, ROUND_DOWN -> 0.00.
        default = _engine(
            PriceSnapshot(expressions={"prompt": "prompt_tokens * 0.005"}),
            scale=2,
        )
        down = _engine(
            PriceSnapshot(expressions={"prompt": "prompt_tokens * 0.005"}),
            scale=2,
            dimension_roundings={"prompt": "ROUND_DOWN"},
        )
        assert default.estimate_charge("gpt-5", _usage(prompt=1)).unwrap().prompt == (
            Decimal("0.01")
        )
        assert down.estimate_charge("gpt-5", _usage(prompt=1)).unwrap().prompt == (
            Decimal("0.00")
        )

    def test_charge_above_max_fails_closed(self):
        engine = _engine(_snapshot(), max_charge=Decimal("1"))
        result = engine.estimate_charge("gpt-5", _usage())
        assert result.is_err()
        assert result.unwrap_err().code == "charge_overflow"

    def test_charge_at_max_allowed(self):
        engine = _engine(_snapshot(), max_charge=Decimal("2.87"))
        assert engine.estimate_charge("gpt-5", _usage()).is_ok()

    def test_expression_error_propagates(self):
        engine = _engine(_snapshot(), max_tokens=100)
        result = engine.estimate_charge("gpt-5", _usage(prompt=200))
        assert result.is_err()
        assert result.unwrap_err().code == "invalid_usage"

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"scale": -1}, "scale"),
            ({"max_charge": Decimal("-1")}, "max_charge"),
            ({"dimension_scales": {"bogus": 2}}, "unknown dimension scales"),
            ({"dimension_roundings": {"bogus": "ROUND_DOWN"}}, "roundings"),
        ],
    )
    def test_constructor_validation(self, kwargs: dict, match: str):
        with pytest.raises(ValueError, match=match):
            _engine(_snapshot(), **kwargs)


class TestNoopRelayBilling:
    async def test_pre_consume_grants_zero_cost_reservation(self):
        billing = NoopRelayBilling()
        result = await billing.pre_consume("req-1", SCOPE, None)
        assert result.is_ok()
        reservation = result.unwrap()
        assert reservation.reservation_id == "noop:req-1"
        assert reservation.estimated_tokens == 0
        assert reservation.estimated_charge == Decimal(0)
        assert reservation.expires_at > datetime.now(UTC)

    async def test_settle_returns_zero_charge_record(self):
        billing = NoopRelayBilling()
        await billing.pre_consume("req-1", SCOPE, None)
        usage = _usage(prompt=7, completion=5)
        result = await billing.settle(
            _reservation("req-1"),
            _convert_result(
                usage, losses=(RelayLoss(field="x", target="y", reason="z"),)
            ),
            status="completed",
        )
        assert result.is_ok()
        record = result.unwrap()
        assert record.charge == Decimal(0)
        assert record.currency == "USD"
        assert record.status == "completed"
        assert record.converter_id == "conv-1"
        assert record.loss_codes == ("z",)
        assert record.scope is SCOPE
        assert record.usage.total_tokens == 12

    async def test_settle_without_usage_defaults_empty(self):
        billing = NoopRelayBilling()
        await billing.pre_consume("req-1", SCOPE, None)
        record = (
            await billing.settle(
                _reservation("req-1"),
                _convert_result(None),
                status="failed",
            )
        ).unwrap()
        assert record.usage.total_tokens == 0
        assert record.status == "failed"

    async def test_settle_unknown_reservation_falls_back_scope(self):
        billing = NoopRelayBilling()
        record = (
            await billing.settle(
                _reservation("ghost"),
                _convert_result(_usage(prompt=1)),
                status="cancelled",
            )
        ).unwrap()
        assert record.scope.tenant_id == "ghost"

    async def test_release_drops_scope(self):
        billing = NoopRelayBilling()
        reservation = (
            await billing.pre_consume("req-1", SCOPE, None)
        ).unwrap()
        await billing.release(reservation)
        record = (
            await billing.settle(
                reservation,
                _convert_result(_usage(prompt=1)),
                status="cancelled",
            )
        ).unwrap()
        assert record.scope.tenant_id == "req-1"


class TestRelayBillingHooks:
    async def _drain(self, hooks: RelayBillingHooks) -> None:
        tasks = list(hooks._background_tasks)  # noqa: SLF001
        if tasks:
            await asyncio.gather(*tasks)

    async def test_pre_consume_delegates_and_times(self):
        delegate = _RecordingDelegate()
        hooks = RelayBillingHooks(delegate)
        result = await hooks.pre_consume("req-1", SCOPE, None)
        assert result.is_ok()
        assert delegate.pre == ["req-1"]
        assert "noop:req-1" in hooks._started  # noqa: SLF001

    async def test_pre_consume_error_not_timed(self):
        class _FailingDelegate:
            async def pre_consume(self, request_id, scope, payload):
                return Err("nope")

        failing = RelayBillingHooks(_FailingDelegate())
        assert (await failing.pre_consume("req-1", SCOPE, None)).is_err()
        assert failing._started == {}  # noqa: SLF001

    async def test_settle_emits_audit_event(self):
        delegate = _RecordingDelegate()
        audit = _RecordingAuditStore()
        hooks = RelayBillingHooks(delegate, audit_store=audit)
        await hooks.pre_consume("req-1", SCOPE, None)
        result = await hooks.settle(
            _reservation("req-1"),
            _convert_result(_usage(prompt=6, completion=5)),
            status="completed",
        )
        assert result.is_ok()
        await self._drain(hooks)
        assert len(audit.events) == 1
        event = audit.events[0]
        assert event.model == "gpt-5"
        assert event.provider == "openai"
        assert event.user_id == "u-1"
        assert event.status == "success"
        assert event.tokens == 11
        assert event.cost == 0.5
        assert isinstance(event.latency_ms, float)
        assert event.metadata["request_id"] == "req-1"
        assert event.metadata["tenant_id"] == "t-1"
        assert event.metadata["loss_codes"] == []

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            ("completed", "success"),
            ("failed", "error"),
            ("truncated", "truncated"),
            ("cancelled", "cancelled"),
        ],
    )
    async def test_settle_status_mapping(
        self, status: str, expected: str
    ) -> None:
        delegate = _RecordingDelegate()
        audit = _RecordingAuditStore()
        hooks = RelayBillingHooks(delegate, audit_store=audit)
        await hooks.pre_consume("req-1", SCOPE, None)
        await hooks.settle(
            _reservation("req-1"),
            _convert_result(_usage(prompt=1)),
            status=status,  # type: ignore[arg-type]
        )
        await self._drain(hooks)
        assert audit.events[0].status == expected

    async def test_settle_error_skips_emission(self):
        delegate = _RecordingDelegate()
        delegate.fail_settle = True
        audit = _RecordingAuditStore()
        hooks = RelayBillingHooks(delegate, audit_store=audit)
        await hooks.pre_consume("req-1", SCOPE, None)
        result = await hooks.settle(
            _reservation("req-1"),
            _convert_result(_usage(prompt=1)),
            status="failed",
        )
        assert result.is_err()
        await self._drain(hooks)
        assert audit.events == []

    async def test_settle_without_timing_reports_zero_latency(self):
        delegate = _RecordingDelegate()
        audit = _RecordingAuditStore()
        hooks = RelayBillingHooks(delegate, audit_store=audit)
        # No pre_consume: latency window unknown -> 0.0.
        await hooks.settle(
            _reservation("ghost"),
            _convert_result(_usage(prompt=1)),
            status="completed",
        )
        await self._drain(hooks)
        assert audit.events[0].latency_ms == 0.0

    async def test_settle_feeds_budget_tracker(self):
        delegate = _RecordingDelegate()
        budget = _RecordingBudgetTracker()
        hooks = RelayBillingHooks(delegate, budget_tracker=budget)
        await hooks.pre_consume("req-1", SCOPE, None)
        await hooks.settle(
            _reservation("req-1"),
            _convert_result(_usage(prompt=6, completion=5)),
            status="completed",
        )
        await self._drain(hooks)
        assert budget.calls == [("gpt-5", 11, 0.5, "t-1")]

    async def test_settle_without_observers_still_ok(self):
        delegate = _RecordingDelegate()
        hooks = RelayBillingHooks(delegate)
        await hooks.pre_consume("req-1", SCOPE, None)
        result = await hooks.settle(
            _reservation("req-1"),
            _convert_result(_usage(prompt=1)),
            status="completed",
        )
        assert result.is_ok()
        await self._drain(hooks)

    async def test_release_delegates_and_drops_timing(self):
        delegate = _RecordingDelegate()
        hooks = RelayBillingHooks(delegate)
        reservation = (
            await hooks.pre_consume("req-1", SCOPE, None)
        ).unwrap()
        await hooks.release(reservation)
        assert delegate.releases == ["noop:req-1"]
        assert hooks._started == {}  # noqa: SLF001


class TestRegisterBoot:
    def test_register_when_governance_missing(self):
        container = _FakeContainer()
        register_relay_billing(container, object())
        assert isinstance(
            container._store[RelayBillingProtocol], NoopRelayBilling  # noqa: SLF001
        )
        assert (
            container._store.get(RelayReservationManager) is None  # noqa: SLF001
        )

    def test_register_when_governance_disabled(self):
        container = _FakeContainer()
        register_relay_billing(container, GovernanceConfig(enabled=False))
        assert isinstance(
            container._store[RelayBillingProtocol], NoopRelayBilling  # noqa: SLF001
        )
        assert (
            container._store.get(RelayReservationManager) is None  # noqa: SLF001
        )

    def test_register_when_enabled_binds_placeholders(self):
        container = _FakeContainer()
        register_relay_billing(container, GovernanceConfig(enabled=True))
        assert isinstance(
            container._store[RelayBillingProtocol], NoopRelayBilling  # noqa: SLF001
        )
        assert isinstance(
            container._store[RelayReservationManager],  # noqa: SLF001
            RelayReservationManager,
        )

    async def test_boot_skips_when_disabled(self):
        container = _FakeContainer()
        await boot_relay_billing(container, GovernanceConfig(enabled=False))
        assert container.binds == []

    async def test_boot_skips_without_database(self):
        container = _FakeContainer()
        register_relay_billing(container, GovernanceConfig(enabled=True))
        container.singleton(
            RelayPriceEstimatorProtocol, _RecordingEstimator()
        )
        await boot_relay_billing(container, GovernanceConfig(enabled=True))
        assert container.binds == []

    async def test_boot_skips_without_any_estimator(self):
        container = _FakeContainer()
        register_relay_billing(container, GovernanceConfig(enabled=True))
        container.singleton(DatabaseProviderProtocol, _FakeDatabase())
        await boot_relay_billing(container, GovernanceConfig(enabled=True))
        assert container.binds == []

    async def test_boot_falls_back_to_cost_estimator(self):
        container = _FakeContainer()
        register_relay_billing(container, GovernanceConfig(enabled=True))
        container.singleton(DatabaseProviderProtocol, _FakeDatabase())

        class _CostEstimator:
            pass

        container.singleton(CostEstimatorProtocol, _CostEstimator())
        await boot_relay_billing(container, GovernanceConfig(enabled=True))
        assert len(container.binds) == 1
        key, value = container.binds[0]
        assert key is RelayBillingProtocol
        assert isinstance(value, RelayBillingHooks)

    async def test_boot_full_binds_hooks_wrapping_service(self):
        container = _full_boot_container()
        audit = _RecordingAuditStore()
        container.singleton(AIAuditStoreProtocol, audit)
        await boot_relay_billing(container, GovernanceConfig(enabled=True))
        assert len(container.binds) == 1
        key, value = container.binds[0]
        assert key is RelayBillingProtocol
        hooks = value
        assert isinstance(hooks, RelayBillingHooks)
        delegate = hooks._delegate  # noqa: SLF001
        assert isinstance(delegate, RelayBillingService)
        assert hooks._audit_store is audit  # noqa: SLF001
        assert hooks._budget_tracker is None  # noqa: SLF001

    async def test_boot_with_event_bus_builds_budget_tracker(self):
        container = _full_boot_container()
        container.singleton(EventBusProtocol, object())
        config = GovernanceConfig(enabled=True, tpm_limit=1000)
        await boot_relay_billing(container, config)
        hooks = container.binds[0][1]
        assert isinstance(hooks, RelayBillingHooks)
        assert hooks._budget_tracker is not None  # noqa: SLF001
