"""Contract for the optional-module surface of `quadkit.testing`.

Beds/clients for companion packages (ai/db/tasks/web, harness environment)
are exposed lazily because the companion may not be installed. When the
module is not part of the installation, attribute access must raise
`AttributeError` naming the missing module — never a bare `ImportError`
from deep inside the import, and never a confusing success.
"""

from __future__ import annotations

from typing import Any

import pytest


def _optional_names() -> dict[str, str]:
    import quadkit.testing as t

    return {
        name: module
        for name, module in t._LAZY_IMPORTS.items()
        if module in t._OPTIONAL_MODULES
    }


def test_optional_surface_is_nonempty_and_stable() -> None:
    """The optional set is exactly the companion beds/clients (9 names)."""
    names = _optional_names()
    assert sorted(names) == [
        "AITestBed",
        "AITestClient",
        "DatabaseTestBed",
        "DatabaseTestClient",
        "IntegrationEnvironment",
        "TaskTestBed",
        "TaskTestClient",
        "WebTestBed",
        "WebTestClient",
    ]


def test_unshipped_module_raises_named_attribute_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulated-uninstalled companions fail with the module path in tow."""
    import quadkit.testing as t

    monkeypatch.setattr(t, "module_shipped", lambda module_path: False)
    for name, module in _optional_names().items():
        monkeypatch.delitem(t.__dict__, name, raising=False)
        with pytest.raises(AttributeError, match="not part of this installation"):
            getattr(t, name)
        assert module  # the mapping itself stays intact


def test_shipped_modules_resolve_when_installed() -> None:
    """Companions present in this env resolve through the lazy facade."""
    import importlib.util

    import quadkit.testing as t

    for name, module in _optional_names().items():
        if importlib.util.find_spec(module) is None:
            pytest.skip(f"{module} not installed here")
        assert getattr(t, name) is not None


def test_unknown_name_raises_plain_attribute_error() -> None:
    import quadkit.testing as t

    with pytest.raises(AttributeError, match="has no attribute"):
        t.__getattr__("definitely_not_a_testing_export")


def test_dir_matches_all() -> None:
    import quadkit.testing as t

    assert set(t.__dir__()) == set(t.__all__)
    assert len(t.__all__) == 88
