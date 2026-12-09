"""Connector security regression tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from quadkit.ai.mcp.connectors.filesystem import FilesystemConnector


@pytest.mark.asyncio
async def test_filesystem_read_blocks_path_traversal(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    (sandbox / "safe.txt").write_text("ok", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    connector = FilesystemConnector(root_dir=str(sandbox))
    result = await connector.call_tool("read_file", {"path": "../secret.txt"})

    assert result.is_error
    assert "outside sandbox" in result.content[0]["text"].lower()


@pytest.mark.asyncio
async def test_filesystem_read_blocks_symlink_escape(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    link = sandbox / "leak.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported in this environment")

    connector = FilesystemConnector(root_dir=str(sandbox))
    result = await connector.call_tool("read_file", {"path": "leak.txt"})

    assert result.is_error
    assert "outside sandbox" in result.content[0]["text"].lower()


@pytest.mark.asyncio
async def test_filesystem_write_denied_in_read_only_mode(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    connector = FilesystemConnector(root_dir=str(sandbox), read_only=True)
    result = await connector.call_tool(
        "write_file", {"path": "new.txt", "content": "nope"}
    )

    assert result.is_error
    assert "read-only" in result.content[0]["text"].lower()
    assert not (sandbox / "new.txt").exists()
