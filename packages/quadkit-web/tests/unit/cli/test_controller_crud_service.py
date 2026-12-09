"""The web generator can target an application-owned CRUD service."""

from pathlib import Path
import subprocess
import sys

import pytest

from quadkit.web.cli.generators.controller import ControllerGenerator


@pytest.mark.parametrize("ops", [None, "get", "list", "create", "update", "delete"])
def test_service_controller_has_selected_delegates_and_resolved_names(
    tmp_path: Path, ops: str | None
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "shop"\nversion = "0.1.0"\n[tool.ruff]\nsrc = ["src"]\n',
        encoding="utf-8",
    )
    out = tmp_path / "src" / "shop" / "controllers"
    ControllerGenerator(out).generate(
        "note", fields_str="title:str", ops=ops, crud_service_module="shop.services"
    )
    target = out / "note_controller.py"
    source = target.read_text(encoding="utf-8")
    assert "from shop.services.note_crud_service import NoteCrudService" in source
    assert "def __init__(self, service: NoteCrudService)" in source
    assert "self.repo" not in source
    for operation in ("create", "get", "list", "update", "delete"):
        assert (f"self.service.{operation}(" in source) == (
            ops is None or ops == operation
        )
    compile(source, str(target), "exec")
    lint = subprocess.run(
        [
            str(Path(sys.executable).with_name("ruff")),
            "check",
            "--isolated",
            "--select",
            "F821",
            str(target),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr


@pytest.mark.parametrize("module", ["foo..bar", "foo.class", "foo;bad"])
def test_invalid_service_module_is_refused_without_writing(
    tmp_path: Path, module: str
) -> None:
    with pytest.raises(ValueError, match="valid Python module name"):
        ControllerGenerator(tmp_path).generate("note", crud_service_module=module)
    assert not list(tmp_path.iterdir())
