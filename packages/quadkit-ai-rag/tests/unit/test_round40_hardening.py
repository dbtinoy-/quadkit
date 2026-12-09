"""Round 40 hardening pins — ai-rag: step failures become Err.

LoadDocumentsStep.execute — when the loader fails with a non-builtin
driver error type, the step returns Err(RAGError), never a raw raise.

Run with: pytest tests/unit/test_round40_hardening.py -v
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.rag.steps.core import LoadDocumentsStep
from quadkit.primitives.pipeline import PipelineContext

pytestmark = pytest.mark.unit


class _DriverError(Exception):
    """Stand-in for a loader/driver error type (not OSError/ValueError)."""


class TestLoadDocumentsStep:
    @pytest.mark.asyncio
    async def test_driver_error_becomes_err(self) -> None:
        loader = MagicMock()
        loader.load = AsyncMock(side_effect=_DriverError("loader backend wedged"))

        step = LoadDocumentsStep("load", loader, source_key="source")

        context = PipelineContext(pipeline_name="test_pipeline")
        context.add_metadata("source", "doc.txt")

        result = await step.execute(context)

        assert result.is_err()
