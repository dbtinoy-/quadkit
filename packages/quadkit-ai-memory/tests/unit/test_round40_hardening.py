"""Round 40 hardening pins — ai-memory: summarisation failures are ConsolidationError.

EpisodicCompressor.compress — a summarise function failing with a
non-builtin driver error raises ConsolidationError (the documented
contract), never the raw driver error.

Run with: pytest tests/unit/test_round40_hardening.py -v
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from quadkit.ai.memory.episodic.compressor import EpisodicCompressor
from quadkit.ai.memory.exceptions import ConsolidationError

pytestmark = pytest.mark.unit


class _DriverError(Exception):
    """Stand-in for an LLM SDK error type (not RuntimeError/ValueError)."""


class TestEpisodicCompressor:
    @pytest.mark.asyncio
    async def test_summarise_driver_error_becomes_consolidation_error(self) -> None:
        secret = "llm sdk wedged at /srv/private/owner-7"

        async def _summarise(entries: list) -> object:
            raise _DriverError(secret)

        compressor = EpisodicCompressor(summarise_fn=_summarise)

        with pytest.raises(ConsolidationError) as raised:
            await compressor.compress([MagicMock()])

        assert "_DriverError" in str(raised.value)
        assert secret not in str(raised.value)
        assert raised.value.__cause__ is None
