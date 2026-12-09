"""Round-55 pins: price-expression parser safety surface.

``test_pricing.py`` pins the happy path and the headline rejections.
These tests pin the remaining safety branches of the restricted parser —
the guarantee that the evaluator is an allow-list, not a filter:
length bound, unsupported characters, negative results, scale and
``max_tokens`` bounds, exponent literals, trailing tokens, ``min``/``max``
arity, and the exact set of allowed dimension names.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from quadkit.ai.governance.relay_billing import evaluate_expression
from quadkit.ai.governance.relay_billing.pricing.parser import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_SCALE,
    MAX_EXPRESSION_LENGTH,
)
from quadkit.contracts.ai.governance import RelayBillingError
from quadkit.contracts.ai.relay import RelayUsage


def make_usage(**overrides: int) -> RelayUsage:
    """Build a RelayUsage with the given token dims."""
    base = {
        "prompt_tokens": 7,
        "completion_tokens": 5,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 2,
        "reasoning_tokens": 1,
        "audio_input_tokens": 4,
        "audio_output_tokens": 6,
        "image_tokens": 8,
        "input_tokens": 10,
        "output_tokens": 11,
    }
    base.update(overrides)
    return RelayUsage(**base)


def _effective(scale: int | None, max_tokens: int | None) -> tuple[int, int]:
    """Fill omitted options with the parser's documented defaults."""
    return (
        DEFAULT_SCALE if scale is None else scale,
        DEFAULT_MAX_TOKENS if max_tokens is None else max_tokens,
    )


def assert_rejected(
    expression: str,
    usage: RelayUsage | None = None,
    *,
    scale: int | None = None,
    max_tokens: int | None = None,
) -> None:
    """Assert the expression fails closed with an invalid_usage error."""
    scale_value, max_tokens_value = _effective(scale, max_tokens)
    result = evaluate_expression(
        expression,
        usage or make_usage(),
        scale=scale_value,
        max_tokens=max_tokens_value,
    )
    assert result.is_err()
    assert isinstance(result.unwrap_err(), RelayBillingError)
    assert result.unwrap_err().code == "invalid_usage"


def assert_ok(
    expression: str,
    expected: Decimal,
    usage: RelayUsage | None = None,
    *,
    scale: int | None = None,
    max_tokens: int | None = None,
) -> None:
    """Assert the expression evaluates to *expected* exactly."""
    scale_value, max_tokens_value = _effective(scale, max_tokens)
    result = evaluate_expression(
        expression,
        usage or make_usage(),
        scale=scale_value,
        max_tokens=max_tokens_value,
    )
    assert result.is_ok(), f"{expression!r} unexpectedly rejected: {result.unwrap_err()}"
    assert result.unwrap() == expected


def test_rejected_expression_does_not_echo_unknown_dimension_text() -> None:
    secret = "BILLING_EXPRESSION_SECRET_SENTINEL"
    result = evaluate_expression(secret, make_usage())
    assert result.is_err()
    assert secret not in result.unwrap_err().message


class TestLengthBound:
    def test_exactly_max_length_is_accepted(self) -> None:
        # Whitespace is a valid (skipped) token — pad to the exact bound.
        padding = MAX_EXPRESSION_LENGTH - len("prompt_tokens")
        assert len(" " * padding + "prompt_tokens") == MAX_EXPRESSION_LENGTH
        assert_ok(" " * padding + "prompt_tokens", Decimal("7"))

    def test_one_over_max_length_is_rejected(self) -> None:
        padding = MAX_EXPRESSION_LENGTH - len("prompt_tokens") + 1
        assert_rejected(" " * padding + "prompt_tokens")


class TestUnsupportedCharacters:
    @pytest.mark.parametrize(
        "expression",
        [
            "prompt_tokens @ 5",
            "'prompt_tokens'",
            '"prompt_tokens"',
            "prompt_tokens \\ 5",
            "prompt_tokens | 5",
            "prompt_tokens ! 5",
            "prompt_tokens & 5",
        ],
    )
    def test_rejects_non_allowlisted_character(self, expression: str) -> None:
        assert_rejected(expression)


class TestArithmeticSafety:
    def test_negative_result_is_rejected(self) -> None:
        # 5 - 10 evaluates fine as arithmetic but violates the
        # non-negative charge invariant.
        assert_rejected("5 - 10")

    def test_negative_scale_is_rejected(self) -> None:
        assert_rejected("prompt_tokens", scale=-1)

    def test_negative_literal_is_rejected(self) -> None:
        # '-' after a value is binary subtraction, not a sign —
        # "5 -1" parses as 5 - 1. A leading sign is a parse error.
        assert_rejected("-5")

    def test_exponent_literals_supported(self) -> None:
        assert_ok("1e2", Decimal("100.0000000000"))
        assert_ok("2.5E1", Decimal("25.0000000000"))

    def test_whitespace_is_ignored(self) -> None:
        assert_ok("  prompt_tokens\t+  1  ", Decimal("8.0000000000"))

    def test_leading_operator_is_rejected(self) -> None:
        assert_rejected("+prompt_tokens")

    @pytest.mark.parametrize(
        "expression",
        [
            "prompt_tokens 5",
            "1 2",
            "(prompt_tokens))",
            "prompt_tokens +",
            "prompt_tokens *",
        ],
    )
    def test_rejects_trailing_and_dangling_tokens(self, expression: str) -> None:
        assert_rejected(expression)


class TestDimensionAllowlist:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("prompt_tokens", 7),
            ("completion_tokens", 5),
            ("cache_read_tokens", 3),
            ("cache_creation_tokens", 2),
            ("reasoning_tokens", 1),
            ("audio_input_tokens", 4),
            ("audio_output_tokens", 6),
            ("image_tokens", 8),
            ("input_tokens", 10),
            ("output_tokens", 11),
            # total_tokens is the derived property (prompt + completion).
            ("total_tokens", 12),
        ],
    )
    def test_every_allowed_dimension_evaluates(self, name: str, expected: int) -> None:
        assert_ok(name, Decimal(expected))

    @pytest.mark.parametrize(
        "name",
        [
            "prompt_tokens2",
            "Prompt_Tokens",  # names are case-sensitive
            "prompt tokens",
            "tokens",
            "price",
        ],
    )
    def test_rejects_unknown_dimension_names(self, name: str) -> None:
        if name == "prompt tokens":
            # Spaces are legal between tokens, so this is two tokens —
            # trailing-token rejection, not the unknown-dimension branch.
            assert_rejected(name)
            return
        assert_rejected(name)

    def test_rejects_attribute_access(self) -> None:
        assert_rejected("prompt_tokens.total")

    def test_rejects_calls_on_dimensions(self) -> None:
        assert_rejected("min(prompt_tokens)")  # arity
        assert_rejected("max(prompt_tokens)")  # arity


class TestExtremeFunctions:
    def test_min_max_with_three_args_rejected(self) -> None:
        assert_rejected("min(prompt_tokens, completion_tokens, 3)")

    def test_nested_min_max(self) -> None:
        assert_ok("min(max(prompt_tokens, completion_tokens), 6)", Decimal("6.0000000000"))
        assert_ok("max(3, min(prompt_tokens, completion_tokens))", Decimal("5.0000000000"))

    def test_literal_and_dimension_mix(self) -> None:
        assert_ok("max(3, prompt_tokens)", Decimal("7.0000000000"))
        assert_ok("min(100, prompt_tokens)", Decimal("7.0000000000"))


class TestTokenMaximum:
    def test_dimension_above_max_tokens_rejected(self) -> None:
        assert_rejected(
            "prompt_tokens", usage=make_usage(prompt_tokens=100), max_tokens=10
        )

    def test_dimension_equal_to_max_tokens_accepted(self) -> None:
        assert_ok(
            "prompt_tokens",
            Decimal("10.0000000000"),
            usage=make_usage(prompt_tokens=10),
            max_tokens=10,
        )
