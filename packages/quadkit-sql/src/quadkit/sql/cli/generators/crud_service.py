"""Generate a CRUD application service over a generated repository."""

from __future__ import annotations

import keyword
from pathlib import Path
from typing import Any

from quadkit.contracts.cli import EntitySpec, resolve_field_specs
from quadkit.contracts.cli.generators import resolve_options
from quadkit.sql.cli.generators.base import GenerationResult, GeneratorBase


class CrudServiceGenerator(GeneratorBase):
    """Generate a service that delegates CRUD to the corresponding repository.

    Unlike the unit-of-work service generator, this service does not own a
    transaction or publish events. It preserves the repository's outcomes.
    """

    name = "crud_service"
    description = "Generate a repository-backed CRUD service"
    default_output_dir = "src/services"
    supports_entity_spec = True

    def __init__(self, output_dir: str | Path = "src/services") -> None:
        super().__init__(output_dir=output_dir)

    def get_name(self) -> str:
        """Return the contributor verb."""
        return self.name

    def get_description(self) -> str:
        """Return the contributor description."""
        return self.description

    def generate(
        self,
        name: str,
        *,
        fields_str: str | None = None,
        entity_spec: EntitySpec | None = None,
        dry_run: bool = False,
        force: bool = False,
        **options: Any,
    ) -> GenerationResult:
        """Stage a service whose signatures reflect the repository outcomes."""
        snake = self._to_snake_case(name)
        if entity_spec is not None and self._to_snake_case(entity_spec.name) != snake:
            raise ValueError(
                f"entity_spec.name {entity_spec.name!r} does not match generator name {name!r}"
            )
        fields = resolve_field_specs(fields_str, entity_spec)
        repository_module = str(
            options.get("repository_module")
            or self._sibling_package(self.output_dir, "repositories")
        )
        exceptions_module = str(
            options.get("exceptions_module") or "quadkit.contracts.exceptions"
        )
        not_found_error = str(options.get("not_found_error") or "NotFoundError")
        for label, value in (
            ("repository_module", repository_module),
            ("exceptions_module", exceptions_module),
            ("not_found_error", not_found_error),
        ):
            parts = value.split(".") if label != "not_found_error" else (value,)
            if any(
                not part.isidentifier() or keyword.iskeyword(part) for part in parts
            ):
                raise ValueError(f"{label} must be a valid Python name")
        content = self.render_template(
            "crud_service.py.jinja2",
            {
                "class_name": self._to_pascal_case(name),
                "snake_name": snake,
                "repository_module": repository_module,
                "exceptions_module": exceptions_module,
                "not_found_error": not_found_error,
                "has_foreign_keys": any(field.fk is not None for field in fields),
                "write_only": any(field.write_only for field in fields),
            },
        )
        self.stage(self.output_dir / f"{snake}_crud_service.py", content)
        return self.finalize(self.commit(resolve_options(dry_run=dry_run, force=force)))


__all__ = ["CrudServiceGenerator"]
