"""Privacy regressions for guard-pipeline logs."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import quadkit.ai.guard.pipeline.guard_pipeline as guard_pipeline_module
from quadkit.ai.guard.pipeline.guard_pipeline import GuardPipeline
from quadkit.ai.guard.pipeline.result import GuardCheckResult
from quadkit.contracts.ai.exceptions import GuardError
from quadkit.result import Ok, Result


class _InputBlockGuard:
    name = "input_block_guard"

    async def check(
        self,
        content: str,
        *,
        messages: object = None,
        metadata: object = None,
    ) -> Result[GuardCheckResult, GuardError]:
        return Ok(
            GuardCheckResult.block(
                self.name,
                reason="PRIVATE_INPUT_REASON_SENTINEL /srv/private/input",
            )
        )


class _OutputBlockGuard:
    name = "output_block_guard"

    async def check(
        self,
        content: str,
        *,
        original_input: str = "",
        metadata: object = None,
    ) -> Result[GuardCheckResult, GuardError]:
        return Ok(
            GuardCheckResult.block(
                self.name,
                reason="PRIVATE_OUTPUT_REASON_SENTINEL /srv/private/output",
            )
        )


@pytest.mark.asyncio
async def test_block_logs_do_not_include_user_content_or_guard_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = MagicMock()
    monkeypatch.setattr(guard_pipeline_module, "logger", logger)
    pipeline = GuardPipeline(
        input_guards=[_InputBlockGuard()],
        output_guards=[_OutputBlockGuard()],
    )

    await pipeline.check_input("PRIVATE_PROMPT_SENTINEL")
    await pipeline.check_output(
        "PRIVATE_RESPONSE_SENTINEL",
        original_input="PRIVATE_ORIGINAL_INPUT_SENTINEL",
    )

    logged = repr(logger.mock_calls)
    assert "input_guard_blocked" in logged
    assert "output_guard_blocked" in logged
    assert "reason_present=True" in logged
    for private_value in (
        "PRIVATE_INPUT_REASON_SENTINEL",
        "PRIVATE_OUTPUT_REASON_SENTINEL",
        "PRIVATE_PROMPT_SENTINEL",
        "PRIVATE_RESPONSE_SENTINEL",
        "PRIVATE_ORIGINAL_INPUT_SENTINEL",
        "/srv/private/input",
        "/srv/private/output",
    ):
        assert private_value not in logged
