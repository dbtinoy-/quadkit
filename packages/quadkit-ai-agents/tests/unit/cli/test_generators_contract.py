"""Generator contract test for the AI agents CLI contributor (quadkit-ai-agents).

Also gates the @INTENT/@TODO marker convention on the rendered agent and
tool stubs — the shared harness scans every emitted ``.py`` for a bare
``# TODO`` and for any ``# @TODO`` missing its ``# @INTENT``.
"""

from __future__ import annotations

from pathlib import Path

from quadkit.ai.agents.cli.contributor import AgentsCliContributor
from quadkit.testing.generators_contract import (
    assert_contributor_generators_render,
)


def test_all_generators_render(tmp_path: Path) -> None:
    """Every declared generator renders into tmp_path."""
    count = assert_contributor_generators_render(
        AgentsCliContributor(), tmp_path=tmp_path
    )
    assert count >= 2
