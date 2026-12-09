"""GuardProtocol types — public type re-exports for the content safety subsystem.

Consumers should import from this module rather than from internal subpackages.
"""

from __future__ import annotations

from quadkit.ai.guard.pipeline.result import (
    AggregateGuardResult,
    GuardAction,
    GuardCheckResult,
)

__all__ = [
    "AggregateGuardResult",
    "GuardAction",
    "GuardCheckResult",
]
