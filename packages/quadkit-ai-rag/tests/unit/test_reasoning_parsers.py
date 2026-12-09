"""Round-59 pins: multi-hop reasoning response parser.

``parse_reasoning_response_text`` feeds the multi-hop reasoning strategy:
its ``is_final``/``confidence``/``next_question`` fields drive the hop
loop (stop on final, stop below threshold, follow the next question).
The parser was untested and had two latent weaknesses now hardened:

- LLM output is not case-stable — headers are now matched
  case-insensitively (previously ``Answer:`` silently dropped the
  whole answer, and the strategy would burn all hops on an empty one).
- ``CONFIDENCE:`` is clamped to ``[0, 1]`` (previously ``CONFIDENCE: 7``
  produced a 7.0 confidence on a field documented as 0.0–1.0, which
  could never fall below the loop's stop threshold).
"""

from __future__ import annotations

from quadkit.ai.rag.reasoning.parsers import parse_reasoning_response_text


def test_happy_path_parses_all_keys() -> None:
    text = (
        "REASONING: First I check the docs.\n"
        "ANSWER: 42\n"
        "CONFIDENCE: 0.9\n"
        "IS_FINAL: yes\n"
    )
    result = parse_reasoning_response_text(text)
    assert result["reasoning"] == "First I check the docs."
    assert result["answer"] == "42"
    assert result["confidence"] == 0.9
    assert result["is_final"] is True
    assert result["next_question"] is None


def test_multi_line_reasoning_and_answer_are_joined() -> None:
    text = (
        "REASONING: line one\n"
        "line two\n"
        "ANSWER: part one\n"
        "part two\n"
        "CONFIDENCE: 0.7\n"
    )
    result = parse_reasoning_response_text(text)
    assert result["reasoning"] == "line one line two"
    assert result["answer"] == "part one part two"
    assert result["confidence"] == 0.7


def test_next_question_header_then_continuation_lines() -> None:
    # Header line empty, content on the following lines.
    text = (
        "ANSWER: partial\n"
        "NEXT_QUESTION:\n"
        "What is the capital of France?\n"
        "Confidence: 0.6\n"
    )
    result = parse_reasoning_response_text(text)
    assert result["next_question"] == "What is the capital of France?"
    assert result["confidence"] == 0.6


def test_headers_are_case_insensitive() -> None:
    text = (
        "Reasoning: thinking lowercase\n"
        "answer: the answer\n"
        "Confidence: 0.8\n"
        "is_final: Yes\n"
        "Next_Question: another hop?\n"
    )
    result = parse_reasoning_response_text(text)
    assert result["reasoning"] == "thinking lowercase"
    assert result["answer"] == "the answer"
    assert result["confidence"] == 0.8
    assert result["is_final"] is True
    assert result["next_question"] == "another hop?"


def test_confidence_is_clamped_to_unit_interval() -> None:
    assert (
        parse_reasoning_response_text("CONFIDENCE: 7")["confidence"] == 1.0
    )
    assert (
        parse_reasoning_response_text("CONFIDENCE: -3")["confidence"] == 0.0
    )
    assert (
        parse_reasoning_response_text("CONFIDENCE: 0.42")["confidence"] == 0.42
    )


def test_malformed_confidence_falls_back_to_neutral() -> None:
    assert parse_reasoning_response_text("CONFIDENCE: high")["confidence"] == 0.5
    assert parse_reasoning_response_text("CONFIDENCE:")["confidence"] == 0.5


def test_empty_text_returns_defaults() -> None:
    result = parse_reasoning_response_text("   \n  ")
    assert result == {
        "reasoning": "",
        "answer": "",
        "confidence": 0.5,
        "is_final": False,
        "next_question": None,
    }


def test_lines_before_any_header_are_ignored() -> None:
    result = parse_reasoning_response_text("chatty preamble\nANSWER: ok")
    assert result["answer"] == "ok"
    assert result["reasoning"] == ""


def test_colons_inside_values_are_preserved() -> None:
    result = parse_reasoning_response_text("ANSWER: time: 12:30 pm")
    assert result["answer"] == "time: 12:30 pm"


def test_crlf_line_endings() -> None:
    result = parse_reasoning_response_text("ANSWER: a\r\nCONFIDENCE: 0.5\r\n")
    assert result["answer"] == "a"
    assert result["confidence"] == 0.5


def test_free_lines_after_scalar_headers_do_not_leak() -> None:
    # IS_FINAL/CONFIDENCE do not open a continuation block — stray lines
    # after them must not corrupt other fields.
    text = "IS_FINAL: no\nCONFIDENCE: 0.5\nstray line\nANSWER: real"
    result = parse_reasoning_response_text(text)
    assert result["is_final"] is False
    assert result["answer"] == "real"


def test_is_final_truthy_variants() -> None:
    for value in ("yes", "YES", "true", "True", "1"):
        assert (
            parse_reasoning_response_text(f"IS_FINAL: {value}")["is_final"] is True
        )
    for value in ("no", "false", "0", "maybe", ""):
        assert (
            parse_reasoning_response_text(f"IS_FINAL: {value}")["is_final"] is False
        )
