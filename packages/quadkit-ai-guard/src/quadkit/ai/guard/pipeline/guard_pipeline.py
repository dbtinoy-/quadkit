"""GuardProtocol pipeline — orchestrates input and output guards.

The pipeline runs guards in registration order. For input guards it
applies them sequentially to the request content; for output guards it
applies them to the LLM response.  Any BLOCK result stops further
evaluation and returns immediately.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeAlias

from quadkit.ai.guard.pipeline.result import (
    AggregateGuardResult,
    GuardAction,
)
from quadkit.contracts.ai.exceptions import GuardError
from quadkit.contracts.ai.guards import GuardResultProtocol
from quadkit.logging import get_logger, safe_error_type
from quadkit.result import Err, Ok, Result

if TYPE_CHECKING:
    from quadkit.contracts.ai.guards import InputGuardProtocol, OutputGuardProtocol

logger = get_logger(__name__)

GuardResult: TypeAlias = Result[GuardResultProtocol, GuardError]
GuardResultOrException: TypeAlias = GuardResult | BaseException


def _safe_guard_failure(error: BaseException) -> GuardError:
    """Wrap a guard failure without preserving its text, details, or cause."""
    return GuardError(
        "Guard evaluation failed",
        details={"error_type": safe_error_type(error)},
    )


class GuardPipeline:
    """Ordered chain of input and output guards.

    Guards are evaluated in order.  For input, content flows through
    each guard; if a guard redacts content, the redacted version is
    passed to subsequent guards.  A BLOCK stops evaluation immediately.

    Args:
        input_guards: Guards to run on user inputs before sending to LLM.
        output_guards: Guards to run on LLM outputs before returning to caller.

    Example::

        pipeline = GuardPipeline(
            input_guards=[
                PromptInjectionDetector(action="block"),
                PIIDetector(action="redact"),
            ],
            output_guards=[
                PIIRedactor(entities=["SSN", "CREDIT_CARD"]),
                LengthGuard(max_chars=10000, action="block"),
            ],
        )

        result = await pipeline.check_input(user_message)
        if result.blocked:
            return Err(GuardViolationError(result))
        safe_input = result.final_content or user_message
    """

    def __init__(
        self,
        input_guards: list[InputGuardProtocol] | None = None,
        output_guards: list[OutputGuardProtocol] | None = None,
        *,
        enable_audit_logging: bool = False,
    ) -> None:
        """Initialise the guard pipeline.

        Args:
            input_guards: Ordered list of input guards to apply.
            output_guards: Ordered list of output guards to apply.
            enable_audit_logging: Emit redacted structured audit logs for
                guard decisions.
        """
        self._input_guards: list[InputGuardProtocol] = input_guards or []
        self._output_guards: list[OutputGuardProtocol] = output_guards or []
        self._enable_audit_logging = enable_audit_logging

    def add_input_guard(self, guard: InputGuardProtocol) -> None:
        """Append an input guard to the pipeline.

        Args:
            guard: GuardProtocol to add.
        """
        self._input_guards.append(guard)

    def add_output_guard(self, guard: OutputGuardProtocol) -> None:
        """Append an output guard to the pipeline.

        Args:
            guard: GuardProtocol to add.
        """
        self._output_guards.append(guard)

    def _emit_audit(self, direction: str, aggregate: AggregateGuardResult) -> None:
        """Emit a redacted audit log for a guard decision."""
        if not self._enable_audit_logging:
            return
        blocked_by = [
            r.guard_name for r in aggregate.results if r.action == GuardAction.BLOCK
        ]
        redacted_by = [
            r.guard_name for r in aggregate.results if r.action == GuardAction.REDACT
        ]
        warned_by = [
            r.guard_name for r in aggregate.results if r.action == GuardAction.WARN
        ]
        logger.info(
            "guard_audit",
            direction=direction,
            action=str(aggregate.action),
            passed=aggregate.passed,
            guards=[r.guard_name for r in aggregate.results],
            blocked_by=blocked_by,
            redacted_by=redacted_by,
            warned_by=warned_by,
        )

    def _ok_audit(
        self, direction: str, aggregate: AggregateGuardResult
    ) -> Result[AggregateGuardResult, GuardError]:
        self._emit_audit(direction, aggregate)
        return Ok(aggregate)

    async def check_input(
        self,
        content: str,
        *,
        messages: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
        parallel: bool = False,
    ) -> Result[AggregateGuardResult, GuardError]:
        """Run all input guards against the content.

        Guards are applied in order.  Redacted content is forwarded to
        subsequent guards.  A BLOCK terminates evaluation immediately.
        If `parallel` is True, all guards are run concurrently and redaction
        chaining is disabled (each operates on the original content).

        Args:
            content: Raw input text to evaluate.
            messages: Optional structured message list for context.
            metadata: Optional request metadata (user_id, model, etc.).
            parallel: Whether to run guards concurrently with asyncio.gather.

        Returns:
            Ok(AggregateGuardResult) combining all individual guard outcomes,
            or Err(GuardError) if a guard fails unexpectedly.
        """
        if not self._input_guards:
            return self._ok_audit(
                "input",
                AggregateGuardResult(
                    passed=True,
                    action=GuardAction.PASS,
                    results=[],
                    final_content=content,
                ),
            )

        results: list[GuardResultProtocol] = []
        current_content = content

        if parallel:
            import asyncio

            coros = [
                guard.check(content, messages=messages, metadata=metadata)
                for guard in self._input_guards
            ]
            check_results: list[GuardResultOrException] = await asyncio.gather(
                *coros, return_exceptions=True
            )

            for _guard, check_result in zip(
                self._input_guards, check_results, strict=False
            ):
                if isinstance(check_result, BaseException):
                    if not isinstance(check_result, Exception):
                        raise check_result
                    return Err(_safe_guard_failure(check_result))

                if check_result.is_err():
                    return Err(_safe_guard_failure(check_result.unwrap_err()))

                res = check_result.unwrap()
                results.append(res)
                logger.debug(
                    "input_guard_evaluated_parallel",
                    guard=res.guard_name,
                    action=res.action,
                )

                if res.action == GuardAction.BLOCK:
                    logger.info(
                        "input_guard_blocked",
                        guard=res.guard_name,
                        reason_present=bool(res.details.get("reason")),
                    )
                    return Ok(
                        AggregateGuardResult(
                            passed=False,
                            action=GuardAction.BLOCK,
                            results=results,
                            final_content=None,
                        )
                    )

            return self._ok_audit(
                "input", AggregateGuardResult.from_results(results, content)
            )

        for guard in self._input_guards:
            try:
                guard_result = await guard.check(
                    current_content,
                    messages=messages,
                    metadata=metadata,
                )
            except Exception as exc:  # noqa: BLE001 — converts a guard failure into a typed Err rather than raising through the pipeline
                return Err(_safe_guard_failure(exc))

            if guard_result.is_err():
                return Err(_safe_guard_failure(guard_result.unwrap_err()))

            res = guard_result.unwrap()
            results.append(res)
            logger.debug(
                "input_guard_evaluated",
                guard=res.guard_name,
                action=res.action,
            )

            if res.action == GuardAction.BLOCK:
                logger.info(
                    "input_guard_blocked",
                    guard=res.guard_name,
                    reason_present=bool(res.details.get("reason")),
                )
                return Ok(
                    AggregateGuardResult(
                        passed=False,
                        action=GuardAction.BLOCK,
                        results=results,
                        final_content=None,
                    )
                )

            if res.action == GuardAction.REDACT and res.redacted_content is not None:
                current_content = res.redacted_content

        return self._ok_audit(
            "input", AggregateGuardResult.from_results(results, current_content)
        )

    async def check_output(
        self,
        content: str,
        *,
        original_input: str | None = None,
        metadata: dict[str, Any] | None = None,
        parallel: bool = False,
    ) -> Result[AggregateGuardResult, GuardError]:
        """Run all output guards against the LLM response.

        Args:
            content: LLM response text to evaluate.
            original_input: The original user input for context.
            metadata: Optional request metadata (model, provider, etc.).
            parallel: Whether to run guards concurrently.

        Returns:
            Ok(AggregateGuardResult) combining all individual guard outcomes.
        """
        if not self._output_guards:
            return self._ok_audit(
                "output",
                AggregateGuardResult(
                    passed=True,
                    action=GuardAction.PASS,
                    results=[],
                    final_content=content,
                ),
            )

        results: list[GuardResultProtocol] = []
        current_content = content

        if parallel:
            import asyncio

            coros = [
                guard.check(content, original_input=original_input, metadata=metadata)
                for guard in self._output_guards
            ]
            check_results: list[GuardResultOrException] = await asyncio.gather(
                *coros, return_exceptions=True
            )

            for _guard, check_result in zip(
                self._output_guards, check_results, strict=False
            ):
                if isinstance(check_result, BaseException):
                    if not isinstance(check_result, Exception):
                        raise check_result
                    return Err(_safe_guard_failure(check_result))

                if check_result.is_err():
                    return Err(_safe_guard_failure(check_result.unwrap_err()))

                res = check_result.unwrap()
                results.append(res)
                logger.debug(
                    "output_guard_evaluated_parallel",
                    guard=res.guard_name,
                    action=res.action,
                )

                if res.action == GuardAction.BLOCK:
                    logger.info(
                        "output_guard_blocked",
                        guard=res.guard_name,
                        reason_present=bool(res.details.get("reason")),
                    )
                    return Ok(
                        AggregateGuardResult(
                            passed=False,
                            action=GuardAction.BLOCK,
                            results=results,
                            final_content=None,
                        )
                    )

            return self._ok_audit(
                "output", AggregateGuardResult.from_results(results, content)
            )

        for guard in self._output_guards:
            try:
                guard_result = await guard.check(
                    current_content,
                    original_input=original_input,
                    metadata=metadata,
                )
            except Exception as exc:  # noqa: BLE001 — converts a guard failure into a typed Err rather than raising through the pipeline
                return Err(_safe_guard_failure(exc))
            if guard_result.is_err():
                return Err(_safe_guard_failure(guard_result.unwrap_err()))

            res = guard_result.unwrap()
            results.append(res)
            logger.debug(
                "output_guard_evaluated",
                guard=res.guard_name,
                action=res.action,
            )

            if res.action == GuardAction.BLOCK:
                logger.info(
                    "output_guard_blocked",
                    guard=res.guard_name,
                    reason_present=bool(res.details.get("reason")),
                )
                return Ok(
                    AggregateGuardResult(
                        passed=False,
                        action=GuardAction.BLOCK,
                        results=results,
                        final_content=None,
                    )
                )

            if res.action == GuardAction.REDACT and res.redacted_content is not None:
                current_content = res.redacted_content

        return self._ok_audit(
            "output", AggregateGuardResult.from_results(results, current_content)
        )


__all__ = ["GuardPipeline"]
