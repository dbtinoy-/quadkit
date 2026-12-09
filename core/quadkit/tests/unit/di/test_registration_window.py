"""Edge semantics of the framework-managed registration window.

``ContainerRegistrarImpl._registration_window`` reopens registration for the
boot phase (``@provide`` factories bind their products after freeze) and
restores the frozen state on exit. These tests pin the three edge
guarantees: the window permits writes while open, it re-freezes when the
boot body raises, and it preserves the unfrozen state when entered
unfrozen.
"""

from __future__ import annotations

import pytest

from quadkit.contracts.exceptions import ContainerError
from quadkit.di.container import Container


class Widget:
    """Trivial registration product."""


def _frozen_container() -> Container:
    container = Container()
    container.singleton(Widget, Widget())
    container.freeze(validate=False)
    assert container.registrar.is_frozen
    return container


class TestRegistrationWindow:
    def test_window_permits_registration_while_frozen(self) -> None:
        container = _frozen_container()

        with container.registrar._registration_window():
            assert not container.registrar.is_frozen
            container.transient(Widget, Widget)

        assert container.registrar.is_frozen
        with pytest.raises(ContainerError, match="frozen"):
            container.transient(Widget, Widget)

    def test_window_restores_frozen_state_on_error(self) -> None:
        container = _frozen_container()

        with pytest.raises(RuntimeError, match="boot boom"):
            with container.registrar._registration_window():
                container.transient(Widget, Widget)
                raise RuntimeError("boot boom")

        assert container.registrar.is_frozen
        with pytest.raises(ContainerError, match="frozen"):
            container.singleton(Widget, Widget())

    def test_window_preserves_unfrozen_state(self) -> None:
        container = Container()

        with container.registrar._registration_window():
            container.transient(Widget, Widget)

        assert not container.registrar.is_frozen
        container.transient(Widget, Widget)  # still open: no raise

    def test_clear_inside_window_succeeds_but_stays_frozen_after(self) -> None:
        container = _frozen_container()

        with container.registrar._registration_window():
            container.clear()

        assert container.registrar.is_frozen
        with pytest.raises(ContainerError, match="frozen"):
            container.clear()
