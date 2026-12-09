"""Repository-backed CRUD generation and real SQLite delegation."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import subprocess
import sys

import pytest

from quadkit.contracts.cli import EntitySpec, FieldSpec
from quadkit.sql.cli.generators import CrudServiceGenerator, DatabaseRepositoryGenerator
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


def test_generator_collision_dry_run_and_spec_validation(tmp_path: Path) -> None:
    gen = CrudServiceGenerator(tmp_path)
    target = tmp_path / "note_crud_service.py"
    assert gen.generate("note", dry_run=True).files_created == [target]
    assert not target.exists()
    assert gen.generate("note").files_created == [target]
    before = target.read_bytes()
    assert gen.generate("note").files_skipped == [target]
    assert target.read_bytes() == before
    assert gen.generate("note", force=True).files_overwritten == [target]
    with pytest.raises(ValueError, match="does not match"):
        gen.generate(
            "note", entity_spec=EntitySpec(name="post", table_name="posts", fields=())
        )


@pytest.mark.parametrize("write_only", [False, True])
async def test_generated_service_delegates_to_real_sqlite_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_only: bool
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "crud-probe"\nversion = "0.1.0"\n'
        '[tool.ruff]\nsrc = ["src"]\n',
        encoding="utf-8",
    )
    package = tmp_path / "src" / "crud_probe"
    repo_dir = package / "repositories"
    service_dir = package / "services"
    fields = [FieldSpec(name="title", type="str", required=True)]
    if write_only:
        fields.append(FieldSpec(name="secret", type="str", write_only=True))
    spec = EntitySpec(name="note", table_name="notes", fields=tuple(fields))
    DatabaseRepositoryGenerator(output_dir=repo_dir).generate("note", entity_spec=spec)
    CrudServiceGenerator(output_dir=service_dir).generate("note", entity_spec=spec)
    service_file = service_dir / "note_crud_service.py"
    source = service_file.read_text(encoding="utf-8")
    assert "quadkit.events" not in source
    assert "SimpleUnitOfWork" not in source
    lint = await asyncio.to_thread(
        subprocess.run,
        [str(Path(sys.executable).with_name("ruff")), "check", str(service_file)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    try:
        repository = importlib.import_module("crud_probe.repositories.note_repository")
        service_module = importlib.import_module(
            "crud_probe.services.note_crud_service"
        )
        database = str(tmp_path / "notes.db")
        provider = SQLiteProvider(database)
        await provider.connect()
        try:
            result = await provider.execute_query(
                "CREATE TABLE notes (id TEXT PRIMARY KEY, title TEXT NOT NULL UNIQUE, "
                "secret TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            assert result.success
            service = service_module.NoteCrudService(
                repository.NoteRepository(provider)
            )
            payload = {"title": "original"}
            if write_only:
                payload["secret"] = "private"
            created = await service.create(payload)
            assert created.is_ok()
            row = created.unwrap()
            item_id = row["id"] if isinstance(row, dict) else row.id
            if write_only:
                assert "secret" not in (await service.get(item_id)).unwrap()
            assert (await service.create(payload)).is_err()
            assert (await service.get("missing")).is_err()

            # Nested repository creates use a savepoint; mapping an expected
            # failure must not poison or commit their caller's transaction.
            async def abort_outer() -> None:
                async with provider.transaction():
                    assert (await service.create(payload)).is_err()
                    assert (await service.create({"title": "rolled back"})).is_ok()
                    raise RuntimeError("abort outer")

            with pytest.raises(RuntimeError, match="abort outer"):
                await abort_outer()
            assert len((await service.list()).unwrap()) == 1
            assert (await service.update(item_id, {"title": "updated"})).is_ok()
            assert (await service.list()).unwrap()[0]["title"] == "updated"
        finally:
            await provider.disconnect()
        restarted = SQLiteProvider(database)
        await restarted.connect()
        try:
            service = service_module.NoteCrudService(
                repository.NoteRepository(restarted)
            )
            assert (await service.get(item_id)).unwrap()["title"] == "updated"
            assert (await service.delete(item_id)).is_ok()
            assert (await service.get(item_id)).is_err()
        finally:
            await restarted.disconnect()
    finally:
        for name in list(sys.modules):
            if name == "crud_probe" or name.startswith("crud_probe."):
                del sys.modules[name]


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("repository_module", "bad..module"),
        ("exceptions_module", "bad;code"),
        ("not_found_error", "Error.name"),
    ],
)
def test_invalid_import_options_refuse_without_writing(
    tmp_path: Path, option: str, value: str
) -> None:
    with pytest.raises(ValueError, match="valid Python name"):
        CrudServiceGenerator(tmp_path).generate("note", **{option: value})
    assert not list(tmp_path.iterdir())


def test_generator_renders_foreign_key_and_context_error_types(tmp_path: Path) -> None:
    spec = EntitySpec(
        name="note",
        table_name="notes",
        fields=(FieldSpec(name="owner_id", type="str", fk="users.id"),),
    )
    CrudServiceGenerator(tmp_path).generate(
        "note",
        entity_spec=spec,
        repository_module="shop.repositories",
        exceptions_module="shop.exceptions",
        not_found_error="NoteNotFoundError",
    )
    source = (tmp_path / "note_crud_service.py").read_text(encoding="utf-8")
    assert "ConflictError | ValidationError | NoteNotFoundError" in source
    assert "from shop.exceptions import NoteNotFoundError" in source
    compile(source, "note_crud_service.py", "exec")
