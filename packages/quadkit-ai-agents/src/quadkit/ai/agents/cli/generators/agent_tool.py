"""`agent-tool` generator — emits a tool factory module (`@tool` + docstring)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from quadkit.codegen.base import GenerationResult, GeneratorBase
from quadkit.contracts.cli.generators import resolve_options

#: Canvas JSON parameter types -> Python annotations emitted in the
#: signature. Anything unmapped renders as ``str`` rather than failing:
#: a model-visible tool must exist with a plain signature, not at all.
_PARAM_TYPES: dict[str, str] = {
    "str": "str",
    "int": "int",
    "float": "float",
    "bool": "bool",
    "dict": "dict[str, Any]",
    "list": "list[Any]",
    "any": "Any",
}


class AgentToolGenerator(GeneratorBase):
    """Generate a tool factory module for agent tool use.

    Usage::

        quadkit gen agent-tool lookup_order

    This creates ``lookup_order_tools.py`` in ``src/tools`` containing a
    ``build_<name>_tools()`` factory with one ``@tool``-decorated async
    function. The JSON schema the model sees is derived from the
    signature and the first docstring line, both emitted exactly
    (generated-architecture plan §3.2). The factory — not a module-level
    global — is the authority boundary: A1 passes application services as
    arguments so the closure carries the caller's scope; A0 keeps the
    body deterministic and dependency-free so the offline ReAct loop can
    execute it without a container.

    A1 S2: ``parameters`` (the canvas config's JSON parameter list) and
    ``description`` flow in as options; with neither, the A0 default
    ``value: str`` echo renders unchanged.
    """

    name = "agent-tool"
    description = (
        "Generate a tool factory module (typed @tool with schema-faithful docstring)"
    )
    default_output_dir = "src/tools"

    def __init__(self, output_dir: str | Path = "src/tools") -> None:
        super().__init__(output_dir=output_dir)

    def generate(
        self,
        name: str,
        *,
        dry_run: bool = False,
        force: bool = False,
        **options: Any,
    ) -> GenerationResult:
        """Generate the tool factory file for *name* (e.g. ``lookup_order``)."""
        module_name = self._to_snake_case(name).removesuffix("_tools")
        description = options.get("description") or (
            f"Run the {module_name} tool deterministically."
        )
        escaped = description.replace("\\", "\\\\").replace('"', '\\"')
        parameters = options.get("parameters") or []
        signature, doc_body, echo_literal = _render_shape(
            module_name, escaped, parameters
        )
        context: dict[str, Any] = {
            "module_name": module_name,
            "class_name": self._to_pascal_case(module_name),
            "description_escaped": escaped,
            "signature": signature,
            "doc_body": doc_body,
            "echo_literal": echo_literal,
        }
        content = self.render_template("agent_tool.py.jinja2", context)
        file_path = self.output_dir / f"{module_name}_tools.py"
        self.stage(file_path, content)
        return self.finalize(self.commit(resolve_options(dry_run=dry_run, force=force)))


def _render_shape(
    module_name: str, escaped: str, parameters: list[Any]
) -> tuple[str, str, str]:
    """Signature, docstring body and echo literal for the given parameters.

    With no parameters this is the A0 shape verbatim (``value: str`` and
    its ``Args:`` block), so the offline ReAct loop keeps its deterministic
    echo body. With parameters the signature mirrors the canvas config
    exactly — the schema the model sees is the signature — and the body
    echoes every model-provided argument.
    """
    if not parameters:
        doc = (
            f'"""{escaped}\n'
            "\n"
            "        Args:\n"
            "            value: Input the tool processes deterministically.\n"
            "\n"
            "        Returns:\n"
            "            Echo payload for the caller.\n"
            '        """'
        )
        return "value: str", doc, '{"value": value}'

    names: list[str] = []
    parts: list[str] = []
    args_lines: list[str] = []
    for raw in parameters:
        if not isinstance(raw, dict):
            continue
        param_name = str(raw.get("name") or "").strip()
        if not param_name or not param_name.replace("_", "").isalnum():
            continue
        if param_name[0].isdigit():
            continue
        param_type = str(raw.get("type") or "str").lower()
        annotation = _PARAM_TYPES.get(param_type, "str")
        required = bool(raw.get("required", True))
        names.append(param_name)
        if required:
            parts.append(f"{param_name}: {annotation}")
        else:
            parts.append(f"{param_name}: {annotation} | None = None")
        args_lines.append(
            f"            {param_name}: The {param_name.replace('_', ' ')} "
            f"the model provides ({param_type})."
        )
    if not names:
        # Every parameter was unusable — fall back to the default shape.
        return _render_shape(module_name, escaped, [])

    signature = ", ".join(parts)
    doc = (
        f'"""{escaped}\n'
        "\n"
        "        Args:\n" + "\n".join(args_lines) + "\n"
        "\n"
        "        Returns:\n"
        "            Echo of the model-provided arguments for the caller.\n"
        '        """'
    )
    echo_literal = "{" + ", ".join(f'"{n}": {n}' for n in names) + "}"
    return signature, doc, echo_literal


__all__ = ["AgentToolGenerator"]
