"""Strict durable JSON must not coerce or silently accept ambiguous values."""

import pytest

from quadkit.serialization.strict_json import (
    snapshot_json,
    strict_json_dumps,
    strict_json_loads,
)


def test_round_trip_and_snapshot_are_detached():
    original = {"items": [None, True, 2, 3.5, {"x": "é"}]}
    copied = snapshot_json(original)
    encoded = strict_json_dumps(original)
    restored = strict_json_loads(encoded)
    original["items"][-1]["x"] = "changed"
    assert copied["items"][-1]["x"] == "é"
    assert restored == copied


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        -float("inf"),
        b"x",
        object(),
        (1,),
        {1: "a"},
        "\ud800",
        {"\ud800": 1},
    ],
)
def test_unsupported_values_are_rejected(value):
    with pytest.raises((ValueError, TypeError, UnicodeError)):
        strict_json_dumps({"x": value})


def test_cycle_and_depth_are_rejected_but_shared_siblings_are_allowed():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="cycle"):
        snapshot_json(cycle)
    root = []
    tail = root
    for _ in range(65):
        child = []
        tail.append(child)
        tail = child
    with pytest.raises(ValueError, match="deeply"):
        snapshot_json(root)
    shared = [1]
    assert snapshot_json([shared, shared]) == [[1], [1]]


@pytest.mark.parametrize(
    "value",
    [
        '{"a":1,"a":2}',
        '{"x":{"a":1,"a":2}}',
        '{"x":NaN}',
        '{"x":1e999}',
        '{"x":"\\ud800"}',
        '{"x":',
    ],
)
def test_invalid_or_ambiguous_persisted_json_is_rejected(value):
    with pytest.raises((ValueError, UnicodeError)):
        strict_json_loads(value)
