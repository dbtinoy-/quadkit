"""Quadkit AI package exceptions."""

from __future__ import annotations

from quadkit.contracts.ai.exceptions import AIError as _ContractsAIError


class AIError(_ContractsAIError):
    """Base exception for quadkit-ai."""

    _code: str = "QK_ERR_AI_005"
