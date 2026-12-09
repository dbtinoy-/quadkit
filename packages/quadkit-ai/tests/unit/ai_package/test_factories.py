"""Tests for quadkit.ai.di.factories."""

from __future__ import annotations


class TestDIFactories:
    """Tests for quadkit.ai.di.factories."""

    def test_factories_module_importable(self) -> None:
        import quadkit.ai.di.factories as factories  # noqa: F401

        assert factories is not None

    def test_factories_all_is_list(self) -> None:
        from quadkit.ai.di import factories

        assert isinstance(factories.__all__, list)
