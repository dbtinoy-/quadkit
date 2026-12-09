"""Domain events for the quadkit-ai-evaluation package.

Emitted when experiment runs progress. Consumed by dashboards, CI
gates, and audit systems.
"""

from __future__ import annotations

from dataclasses import dataclass

from quadkit.contracts.domain.events import DomainEvent

__all__ = [
    "EvaluationRunCompletedEvent",
    "EvaluationRunStartedEvent",
]


@dataclass(frozen=True, init=False)
class EvaluationRunStartedEvent(DomainEvent):
    """Emitted when an experiment run is started or resumed.

    Consumed by: dashboards, CI, audit.
    """

    run_id: str
    experiment: str
    seed: int


@dataclass(frozen=True, init=False)
class EvaluationRunCompletedEvent(DomainEvent):
    """Emitted when an experiment run reaches a terminal status.

    Consumed by: dashboards, CI, audit.
    """

    run_id: str
    status: str
