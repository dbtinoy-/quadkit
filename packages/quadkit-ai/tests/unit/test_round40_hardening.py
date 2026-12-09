"""Round 40 hardening pins — quadkit-ai: driver errors degrade per contract.

AIProvider.shutdown — a sub-provider whose shutdown fails with a
non-builtin driver error is logged and skipped; the rest of the
teardown proceeds (best-effort shutdown).

Run with: pytest tests/unit/test_round40_hardening.py -v
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import quadkit.ai.di.provider as provider_module
from quadkit.ai.di.provider import AIProvider

pytestmark = pytest.mark.unit


class _DriverError(Exception):
    """Stand-in for a driver/SDK error type (not OSError/ConnectionError)."""


class TestProviderShutdown:
    @pytest.mark.asyncio
    async def test_sub_provider_driver_error_does_not_block_teardown(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        logger = MagicMock()
        monkeypatch.setattr(provider_module, "logger", logger)
        provider = AIProvider()

        broken = MagicMock()
        broken.name = "llm"
        private_error = "client pool wedged at /srv/private/tenant-42"
        broken.shutdown = AsyncMock(side_effect=_DriverError(private_error))
        provider._llm_sub = broken

        healthy = MagicMock()
        healthy.name = "vector"
        healthy.shutdown = AsyncMock()
        provider._vector_sub = healthy

        # Must not raise — the broken sub-provider is logged and skipped,
        # the healthy one still tears down.
        await provider.shutdown()

        broken.shutdown.assert_awaited_once()
        healthy.shutdown.assert_awaited_once()
        logged = repr(logger.mock_calls)
        assert "_DriverError" in logged
        assert private_error not in logged
        assert "/srv/private/tenant-42" not in logged
        assert "subsystem" not in logged
