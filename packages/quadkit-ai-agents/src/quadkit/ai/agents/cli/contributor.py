"""AI agents package CLI contributor."""

from __future__ import annotations

from quadkit.contracts.cli.contributions import CommandContribution
from quadkit.contracts.cli.types import GeneratorDefinition


class AgentsCliContributor:
    """CLI contributor for the quadkit-ai-agents package.

    A0 seams: two generators the builder can call — ``agent`` (the
    AgentBuilder assembly module) and ``agent-tool`` (the tool factory
    module). No palette kind and no graph verb is implied: verbs in the
    capability catalogue derive from these `GeneratorDefinition`s only.
    """

    @property
    def contributor_id(self) -> str:
        """Return the contributor identifier."""
        return "agents"

    def get_generators(self) -> list[GeneratorDefinition]:
        """Return generator definitions for agents."""
        return [
            GeneratorDefinition(
                name="agent",
                title="Generate Agent",
                description=(
                    "Generate an agent assembly module with AgentBuilder "
                    "assembly and SYSTEM_PROMPT"
                ),
                contributor="agents",
                generator_path=(
                    "quadkit.ai.agents.cli.generators.agent:AgentGenerator"
                ),
                default_output_dir="src/agents",
            ),
            GeneratorDefinition(
                name="agent-tool",
                title="Generate Agent Tool",
                description=(
                    "Generate a tool factory module with a typed @tool "
                    "and schema-faithful docstring"
                ),
                contributor="agents",
                generator_path=(
                    "quadkit.ai.agents.cli.generators.agent_tool:AgentToolGenerator"
                ),
                default_output_dir="src/tools",
            ),
        ]

    def get_commands(self) -> list[CommandContribution]:
        """Return contributed commands (none for A0 — seams are generators)."""
        return []


__all__ = ["AgentsCliContributor"]
