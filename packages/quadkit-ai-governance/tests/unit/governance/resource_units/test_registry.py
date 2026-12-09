"""Tests for ResourceUnitRegistry (LXF-001).

RED phase — these fail because the registry doesn't exist yet.
"""

from __future__ import annotations

import pytest

pytest.importorskip("quadkit.ai.governance.resource.registry")


class TestResourceUnitRegistry:
    def test_construct_empty(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
        )

        registry = ResourceUnitRegistry()
        assert registry.list_units() == []
        assert registry.get_unit("nonexistent") is None

    def test_register_and_lookup(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
            ResourceWindowKind,
        )

        unit = ResourceUnit(
            name="render_minutes",
            unit_kind="minutes",
            window_kind=ResourceWindowKind.SLIDING,
        )
        registry = ResourceUnitRegistry()
        registry.register(unit)
        assert registry.get_unit("render_minutes") is unit
        assert registry.list_units() == [unit]

    def test_register_overwrites(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
            ResourceWindowKind,
        )

        a = ResourceUnit(name="u1", unit_kind="count")
        b = ResourceUnit(name="u1", unit_kind="updated")
        registry = ResourceUnitRegistry()
        registry.register(a)
        registry.register(b)
        assert registry.get_unit("u1") is b
        assert registry.get_unit("u1").unit_kind == "updated"

    def test_from_list(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
        )

        units = [
            ResourceUnit(name="u1", unit_kind="count"),
            ResourceUnit(name="u2", unit_kind="minutes"),
        ]
        registry = ResourceUnitRegistry.from_list(units)
        assert registry.get_unit("u1") is units[0]
        assert registry.get_unit("u2") is units[1]
        assert len(registry.list_units()) == 2

    def test_from_list_empty(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )

        registry = ResourceUnitRegistry.from_list([])
        assert registry.list_units() == []

    def test_register_rejects_unknown_window_kind(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
        )

        registry = ResourceUnitRegistry()
        foreign = ResourceUnit(name="typo", unit_kind="count", window_kind="hourly")
        with pytest.raises(ValueError, match="Unknown window kind"):
            registry.register(foreign)
        assert registry.get_unit("typo") is None

    def test_register_rejects_non_unit(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )

        registry = ResourceUnitRegistry()
        with pytest.raises(ValueError, match="expected a ResourceUnit"):
            registry.register({"name": "dict-entry"})

    def test_from_list_rejects_unknown_window_kind(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
            ResourceWindowKind,
        )

        good = ResourceUnit(
            name="ok", unit_kind="count", window_kind=ResourceWindowKind.SLIDING
        )
        bad = ResourceUnit(name="bad", unit_kind="count", window_kind="hourly")
        with pytest.raises(ValueError, match="Unknown window kind"):
            ResourceUnitRegistry.from_list([good, bad])

    def test_register_accepts_all_known_kinds(self):
        from quadkit.ai.governance.resource.registry import (
            ResourceUnitRegistry,
        )
        from quadkit.contracts.ai.governance.resource_unit import (
            ResourceUnit,
            ResourceWindowKind,
        )

        registry = ResourceUnitRegistry()
        for kind in ResourceWindowKind:
            registry.register(
                ResourceUnit(name=kind.value, unit_kind="count", window_kind=kind)
            )
        assert len(registry.list_units()) == 3
