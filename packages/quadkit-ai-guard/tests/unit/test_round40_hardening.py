"""Round 40 hardening pins — ai-guard: LLM guard failures take the documented path.

LLMInjectionGuard.check — an LLM client failure with a non-builtin
driver error takes the fail-open/fail-closed path (Err(GuardError)
under the default fail-closed mode), never escapes raw.

Run with: pytest tests/unit/test_round40_hardening.py -v
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.guard.input.llm_injection import LLMInjectionDetector

pytestmark = pytest.mark.unit


class _DriverError(Exception):
    """Stand-in for an LLM SDK error type (not OSError/RuntimeError)."""


class TestInjectionGuardFailClosed:
    @pytest.mark.asyncio
    async def test_llm_driver_error_fails_closed(self) -> None:
        llm = MagicMock()
        llm.complete = AsyncMock(side_effect=_DriverError("llm sdk wedged"))

        guard = LLMInjectionDetector(llm, fail_open=False)

        result = await guard.check("hello")

        assert result.is_err()

    @pytest.mark.asyncio
    async def test_llm_driver_error_fails_open_when_configured(self) -> None:
        llm = MagicMock()
        llm.complete = AsyncMock(side_effect=_DriverError("llm sdk wedged"))

        guard = LLMInjectionDetector(llm, fail_open=True)

        result = await guard.check("hello")

        assert result.is_ok()
