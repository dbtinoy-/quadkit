"""Per-node execution policy (on_error / max_retries)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

OnErrorMode = Literal["fail", "skip", "retry"]
_VALID_ON_ERROR = ("fail", "skip", "retry")


@dataclass(frozen=True, slots=True)
class NodeExecutionPolicy:
    """Policy for one node's failure behavior.

    Attributes:
        on_error: ``"fail"`` (default) raises NodeExecutionError and halts the
            workflow; ``"skip"`` records the error in state and continues
            with empty output; ``"retry"`` retries up to ``max_retries``
            additional attempts before applying ``"fail"``.
        max_retries: For ``on_error="retry"``, number of additional attempts
            after the first failure (0 = no retries).
        retry_delay_seconds: Seconds to wait between retry attempts
            (default 0 — no delay).
    """

    on_error: OnErrorMode = "fail"
    max_retries: int = 0
    retry_delay_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.on_error not in _VALID_ON_ERROR:
            raise ValueError(
                f"on_error must be one of {_VALID_ON_ERROR}, got {self.on_error!r}"
            )
        if self.max_retries < 0:
            raise ValueError(
                f"max_retries must be non-negative, got {self.max_retries}"
            )
        if self.retry_delay_seconds < 0:
            raise ValueError(
                "retry_delay_seconds must be non-negative, "
                f"got {self.retry_delay_seconds}"
            )


__all__ = ["NodeExecutionPolicy"]
