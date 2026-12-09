"""Scenario tests for the relay billing price-expression parser.

``evaluate_expression`` is the restricted parser/evaluator behind relay
billing.  These tests exercise the full surface through the public API:

* arithmetic (precedence, parentheses, floats, exponents, min/max),
* every allowed usage dimension,
* rounding/scale semantics,
* and every safety rejection (length, characters, unknown dimensions,
  negative/oversized usage, division by zero, negative results, deep
  nesting, disallowed calls) surfacing as ``RelayBillingError`` with
  code ``invalid_usage``.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

import pytest

from quadkit.ai.governance.relay_billing.pricing.parser import (
    MAX_EXPRESSION_LENGTH,
    evaluate_expression,
)
from quadkit.contracts.ai.governance import RelayBillingError
from quadkit.contracts.ai.relay import RelayUsage


def _usage(**kwargs: int) -> RelayUsage:
    return RelayUsage(**kwargs)


def _eval(expression: str, usage: RelayUsage, **kwargs: int) -> Decimal:
    result = evaluate_expression(expression, usage, **kwargs)
    assert result.is_ok(), str(result.unwrap_err())
    return result.unwrap()


def _err(expression: str, usage: RelayUsage | None = None, **kwargs: int) -> RelayBillingError:
    result = evaluate_expression(expression, usage or _usage(), **kwargs)
    assert result.is_err()
    error = result.unwrap_err()
    assert isinstance(error, RelayBillingError)
    assert error.code == "invalid_usage"
    return error


class TestArithmetic:
    def test_plain_number(self) -> None:
        assert _eval("3.5", _usage()) == Decimal("3.5")

    def test_integer_and_exponent_literals(self) -> None:
        assert _eval("1e2", _usage()) == Decimal("100")
        assert _eval("2E-2", _usage()) == Decimal("0.02")

    def test_addition_and_subtraction(self) -> None:
        assert _eval("prompt_tokens + completion_tokens", _usage(prompt_tokens=7, completion_tokens=3)) == 10
        assert _eval("prompt_tokens - completion_tokens", _usage(prompt_tokens=7, completion_tokens=3)) == 4

    def test_multiplication_division_and_precedence(self) -> None:
        usage = _usage(prompt_tokens=10, completion_tokens=4)
        assert _eval("prompt_tokens * 2", usage) == 20
        assert _eval("prompt_tokens / 4", usage) == Decimal("2.5")
        # * binds tighter than +
        assert _eval("1 + prompt_tokens * 2", usage) == 21
        assert _eval("(1 + prompt_tokens) * 2", usage) == 22

    def test_whitespace_is_ignored(self) -> None:
        assert _eval("  2 *  3 + 4  ", _usage()) == 10

    def test_min_and_max(self) -> None:
        usage = _usage(prompt_tokens=5, completion_tokens=9)
        assert _eval("min(prompt_tokens, completion_tokens)", usage) == 5
        assert _eval("max(prompt_tokens, completion_tokens)", usage) == 9
        assert _eval("min(2.5, 3)", _usage()) == Decimal("2.5")
        # min/max compose with arithmetic
        assert _eval("max(min(prompt_tokens, 3), 1)", usage) == 3

    def test_nested_parentheses(self) -> None:
        usage = _usage(prompt_tokens=8)
        assert _eval("((prompt_tokens + 1) * (2 - 1))", usage) == 9


class TestUsageDimensions:
    @pytest.mark.parametrize(
        "dimension",
        [
            "prompt_tokens",
            "completion_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "reasoning_tokens",
            "audio_input_tokens",
            "audio_output_tokens",
            "image_tokens",
            "input_tokens",
            "output_tokens",
            "total_tokens",
        ],
    )
    def test_every_allowed_dimension_resolves(self, dimension: str) -> None:
        if dimension == "total_tokens":
            # total_tokens is a derived property, not a RelayUsage field.
            usage = _usage(prompt_tokens=6, completion_tokens=5)
        else:
            usage = _usage(**{dimension: 11})
        assert _eval(f"{dimension} * 2", usage) == 22

    def test_total_tokens_uses_override(self) -> None:
        usage = RelayUsage(prompt_tokens=10, completion_tokens=10, total_tokens_override=25)
        assert _eval("total_tokens", usage) == 25


class TestRounding:
    def test_default_scale_rounds_half_up(self) -> None:
        # 1/3 quantized to 10 places with ROUND_HALF_UP
        assert _eval("1 / 3", _usage()) == Decimal("0.3333333333")

    def test_explicit_scale(self) -> None:
        assert _eval("10 / 4", _usage(), scale=2) == Decimal("2.50")
        assert _eval("0.0001", _usage(), scale=2) == Decimal("0.00")

    def test_rounding_mode_is_respected(self) -> None:
        assert _eval("2.351", _usage(), scale=2, rounding=ROUND_DOWN) == Decimal("2.35")
        # half-up (default) rounds 2.355 up at scale 2... 2.355 → 2.36
        assert _eval("2.355", _usage(), scale=2) == Decimal("2.36")

    def test_negative_scale_rejected(self) -> None:
        _err("1", _usage(), scale=-1)


class TestSafetyRejections:
    def test_empty_expression(self) -> None:
        _err("")
        _err("   ")

    def test_expression_too_long(self) -> None:
        long_expr = "1 + " * (MAX_EXPRESSION_LENGTH // 2)
        assert len(long_expr) > MAX_EXPRESSION_LENGTH
        error = _err(long_expr)
        assert "exceeds" in error.message

    @pytest.mark.parametrize("expr", ["1 & 2", "1; 2", "1 $ 1", "a.b"])
    def test_unsupported_characters(self, expr: str) -> None:
        error = _err(expr)
        assert "unsupported character" in error.message

    def test_unknown_dimension_rejected(self) -> None:
        private_dimension = "private-usage-dimension-tenant-42"
        error = _err(f"{private_dimension} + 1")
        assert "unknown usage dimension" in error.message.lower()
        assert private_dimension not in error.message

    def test_negative_usage_dimension_rejected(self) -> None:
        error = _err("prompt_tokens", _usage(prompt_tokens=-1))
        assert "negative usage dimension" in error.message.lower()

    def test_oversized_usage_dimension_rejected(self) -> None:
        error = _err(
            "prompt_tokens",
            _usage(prompt_tokens=10**6),
            max_tokens=1000,
        )
        assert "exceeds maximum" in error.message

    def test_division_by_zero_rejected(self) -> None:
        error = _err("prompt_tokens / 0", _usage(prompt_tokens=5))
        assert "division by zero" in error.message.lower()

    def test_negative_result_rejected(self) -> None:
        error = _err("1 - prompt_tokens", _usage(prompt_tokens=5))
        assert "negative price result" in error.message.lower()

    def test_arbitrary_call_rejected(self) -> None:
        private_function = "private_function_tenant_42"
        error = _err(f"{private_function}(1, 2)")
        assert "function calls are not allowed" in error.message.lower()
        assert private_function not in error.message

    def test_min_with_wrong_arity_rejected(self) -> None:
        _err("min(1)")

    def test_max_missing_comma_rejected(self) -> None:
        _err("max(1 2)")

    def test_unbalanced_parens_rejected(self) -> None:
        _err("(1 + 2")
        _err("1 + 2)")

    def test_trailing_tokens_rejected(self) -> None:
        _err("1 2")
        _err("1 +")

    def test_deep_nesting_rejected(self) -> None:
        _err("(" * 200 + "1" + ")" * 200)

    def test_error_carries_invalid_usage_code(self) -> None:
        error = _err("1 / 0")
        assert isinstance(error, RelayBillingError)


class TestResultType:
    def test_returns_rounded_decimal(self) -> None:
        result = evaluate_expression("prompt_tokens", _usage(prompt_tokens=7))
        assert result.is_ok()
        value = result.unwrap()
        assert isinstance(value, Decimal)
        assert value == Decimal("7.0000000000")
