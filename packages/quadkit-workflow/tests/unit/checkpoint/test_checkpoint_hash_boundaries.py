"""Strict content hash identity and legacy cutover regressions."""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import json  # noqa: TID251 — compare the legacy stdlib encoding
import math

import pytest

from quadkit.contracts.workflow.content_checkpoint import ContentCheckpointKey


def compute(inputs, config=None):
    return ContentCheckpointKey.compute("stage", "tenant", inputs, "v1", config or {})


def test_domain_separation_and_stable_canonical_order() -> None:
    value = {"b": [1, "é"], "a": True}
    legacy = hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).digest()
    first = compute(value)
    assert first.input_hash != legacy
    assert first == compute({"a": True, "b": [1, "é"]})
    assert first != compute({"a": True, "b": [1.0, "é"]})


@pytest.mark.parametrize(
    "value",
    [
        date(2026, 1, 1),
        datetime(2026, 1, 1),
        (1, 2),
        {1: "x"},
        float("nan"),
        math.inf,
        object(),
        "\ud800",
    ],
)
def test_rejects_coercions_and_invalid_json(value) -> None:
    with pytest.raises((TypeError, ValueError, UnicodeError)):
        compute({"value": value})
    with pytest.raises((TypeError, ValueError, UnicodeError)):
        compute({}, {"value": value})


def test_cycles_depth_and_repeated_references() -> None:
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="cycle"):
        compute({"x": cycle})
    nested = None
    for _ in range(102):
        nested = [nested]
    with pytest.raises(ValueError, match="depth"):
        compute({"x": nested})
    shared = [1]
    assert compute({"x": shared, "y": shared}) == compute({"x": [1], "y": [1]})
