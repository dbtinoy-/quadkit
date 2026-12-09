from __future__ import annotations

from typing import Any


def parse_reasoning_response_text(text: str) -> dict[str, Any]:
    """Parse a reasoning response text into structured parts.

    Expected keys in text (matched case-insensitively — LLM output is
    not case-stable): ``REASONING:``, ``ANSWER:``, ``CONFIDENCE:``,
    ``IS_FINAL:``, ``NEXT_QUESTION:``.

    Continuation lines (anything after a header's own line, up to the
    next header) are appended to that key's value.  ``CONFIDENCE`` is
    clamped to ``[0, 1]`` — it feeds ``ReasoningStep.confidence``,
    which is documented as a 0.0–1.0 score.  Unparseable confidence
    falls back to the neutral 0.5.
    """
    result: dict[str, Any] = {
        "reasoning": "",
        "answer": "",
        "confidence": 0.5,
        "is_final": False,
        "next_question": None,
    }

    lines = text.strip().split("\n")
    current_key: str | None = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        lower = line.lower()
        if lower.startswith("reasoning:"):
            current_key = "reasoning"
            result["reasoning"] = line.split(":", 1)[1].strip()
        elif lower.startswith("answer:"):
            current_key = "answer"
            result["answer"] = line.split(":", 1)[1].strip()
        elif lower.startswith("confidence:"):
            try:
                confidence = float(line.split(":", 1)[1].strip())
            except ValueError:
                confidence = 0.5
            result["confidence"] = min(1.0, max(0.0, confidence))
        elif lower.startswith("is_final:"):
            is_final_str = line.split(":", 1)[1].strip().lower()
            result["is_final"] = is_final_str in ("yes", "true", "1")
        elif lower.startswith("next_question:"):
            current_key = "next_question"
            result["next_question"] = line.split(":", 1)[1].strip()
        elif current_key is not None and line:
            result[current_key] = (
                f"{result[current_key]} {line}".strip()
                if isinstance(result[current_key], str)
                else line
            )

    return result
