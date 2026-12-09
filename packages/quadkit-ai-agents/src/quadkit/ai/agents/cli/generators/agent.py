"""`agent` generator — emits an AgentBuilder assembly module."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from quadkit.codegen.base import GenerationResult, GeneratorBase
from quadkit.contracts.cli.generators import resolve_options
from quadkit.serialization import dumps_str


class AgentGenerator(GeneratorBase):
    """Generate an agent assembly module (`AgentBuilder` + `SYSTEM_PROMPT`).

    Usage::

        quadkit gen agent Support

    This creates ``support_agent.py`` in ``src/agents`` containing the
    `AgentBuilder` assembly described in the generated-architecture plan
    (§3.3): a name constant, a system-prompt constant and a
    ``build_<name>_agent(tools)`` factory. The factory takes the tool
    mapping per request — the authority boundary — and A1 wires the
    composition root around it.

    A1 S2: the builder passes the canvas config through as options
    (``system_prompt``, ``strategy``, ``max_iterations``, ``description``)
    so the emitted assembly is a faithful projection of the node; with no
    options the output is the A0 default, unchanged.
    """

    name = "agent"
    description = "Generate an agent assembly module (AgentBuilder + SYSTEM_PROMPT)"
    default_output_dir = "src/agents"

    def __init__(self, output_dir: str | Path = "src/agents") -> None:
        super().__init__(output_dir=output_dir)

    def generate(
        self,
        name: str,
        *,
        dry_run: bool = False,
        force: bool = False,
        **options: Any,
    ) -> GenerationResult:
        """Generate the agent assembly file for *name* (e.g. ``Support``)."""
        module_name = self._to_snake_case(name).removesuffix("_agent")
        system_prompt = options.get("system_prompt") or (
            f"You are the {module_name} agent. Use the provided tools before answering.\n"
            "Never invent facts a tool did not return. If a tool reports not found, "
            "say so plainly."
        )
        description = options.get("description") or (
            f"Agent {module_name} assembly (generated)."
        )
        context: dict[str, Any] = {
            "module_name": module_name,
            "class_name": self._to_pascal_case(module_name),
            # dumps_str gives a Python-safe one-line literal: quotes,
            # newlines and backslashes in an authored prompt cannot break
            # the emitted triple-quoted constant.
            "system_prompt_literal": dumps_str(system_prompt),
            "description_escaped": description.replace("\\", "\\\\").replace(
                '"', '\\"'
            ),
            "strategy": options.get("strategy") or "react",
            "max_iterations": int(options.get("max_iterations") or 5),
        }
        content = self.render_template("agent.py.jinja2", context)
        file_path = self.output_dir / f"{module_name}_agent.py"
        self.stage(file_path, content)
        return self.finalize(self.commit(resolve_options(dry_run=dry_run, force=force)))


__all__ = ["AgentGenerator"]
