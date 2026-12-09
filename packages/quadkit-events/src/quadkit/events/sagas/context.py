"""SagaProtocol context and result types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from quadkit.events.exceptions import EventStoreError
from quadkit.serialization.strict_json import snapshot_json

if TYPE_CHECKING:
    from quadkit.events.sagas.types import SagaRecord


@dataclass
class SagaContext:
    """Mutable context passed through all saga steps."""

    saga_id: str
    saga_name: str
    data: dict[str, Any] = field(default_factory=dict)
    step_results: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class SagaStepResult:
    """Result returned from a single saga step."""

    success: bool
    output: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @classmethod
    def Ok(cls, output: dict[str, Any] | None = None) -> SagaStepResult:
        """Create a successful result."""
        return cls(success=True, output=output or {})

    @classmethod
    def fail(cls, error: str) -> SagaStepResult:
        """Create a failed result."""
        return cls(success=False, error=error)


def _snapshot_recovery_context(
    record: SagaRecord, context: SagaContext | None
) -> SagaContext | None:
    """Validate and detach an optional operator-reconstructed context."""
    if context is None:
        return None
    try:
        if (
            type(context) is not SagaContext
            or type(context.saga_id) is not str
            or context.saga_id != record.saga_id
            or type(context.saga_name) is not str
            or context.saga_name != record.saga_name
            or type(context.data) is not dict
            or type(context.step_results) is not dict
            or type(context.metadata) is not dict
        ):
            raise ValueError("Invalid recovery context")
        return SagaContext(
            saga_id=record.saga_id,
            saga_name=record.saga_name,
            data=snapshot_json(context.data),
            step_results=snapshot_json(context.step_results),
            metadata=snapshot_json(context.metadata),
        )
    except Exception:  # noqa: BLE001 — untrusted context may contain private data
        raise EventStoreError("Invalid reconstructed saga context") from None
