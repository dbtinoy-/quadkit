"""Tests for the fail-closed MCP → agent tool adapter (plan 08 §1.3)."""

import asyncio
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.mcp.adapters.agent_tools import MCPToolAdapter, register_mcp_tools
from quadkit.ai.mcp.client.core import MCPClient
from quadkit.ai.mcp.exceptions import MCPError
from quadkit.ai.mcp.types import MCPToolResult
from quadkit.contracts.ai.agents import ToolError, ToolRegistryProtocol


@pytest.fixture
def mock_mcp_client() -> AsyncMock:
    client = AsyncMock(spec=MCPClient)

    # Setup list_tools
    tool1 = {
        "name": "test_tool",
        "description": "A test tool",
        "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
    }
    client.list_tools.return_value = [tool1]

    # Setup call_tool
    result = MCPToolResult(
        is_error=False,
        content=[{"type": "text", "text": "Tool response"}],
    )
    client.call_tool.return_value = result

    return client


@pytest.fixture
def mock_registry() -> MagicMock:
    registry = MagicMock(spec=ToolRegistryProtocol)
    registry.get.return_value = None
    return registry


@pytest.mark.asyncio
async def test_mcp_tool_adapter(mock_mcp_client: AsyncMock) -> None:
    """Test MCPToolAdapter execution."""
    adapter = MCPToolAdapter(
        client=mock_mcp_client,
        name="test_tool",
        description="A test tool",
        parameters_schema={"type": "object", "properties": {"a": {"type": "string"}}},
    )

    assert adapter.name == "test_tool"
    assert adapter.description == "A test tool"
    assert "a" in adapter.parameters_schema["properties"]

    # Test execution
    result = await adapter.execute(a="value")

    mock_mcp_client.call_tool.assert_awaited_once_with("test_tool", {"a": "value"})
    assert result == "Tool response"


@pytest.mark.asyncio
async def test_register_mcp_tools(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Allow-listed registration discovers and registers the listed tools."""
    count = await register_mcp_tools(
        mock_mcp_client, mock_registry, allow_list=["test_tool"]
    )

    mock_mcp_client.list_tools.assert_awaited_once()
    assert count == 1

    # Check that registry.register was called
    mock_registry.register.assert_called_once()

    # Verify the registered adapter
    registered_adapter = mock_registry.register.call_args[0][0]
    assert isinstance(registered_adapter, MCPToolAdapter)
    assert registered_adapter.name == "test_tool"


@pytest.mark.asyncio
async def test_register_filters_to_allow_list(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Only allow-listed tools register — discovery alone reaches nothing."""
    extra = {
        "name": "other_tool",
        "description": "not listed",
        "inputSchema": {"type": "object", "properties": {}},
    }
    mock_mcp_client.list_tools.return_value = [
        *mock_mcp_client.list_tools.return_value,
        extra,
    ]

    count = await register_mcp_tools(
        mock_mcp_client, mock_registry, allow_list=["test_tool"]
    )

    assert count == 1
    mock_registry.register.assert_called_once()
    registered = mock_registry.register.call_args[0][0]
    assert registered.name == "test_tool"


@pytest.mark.asyncio
async def test_register_missing_allow_listed_tool_raises(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """An allow-listed tool the server did not advertise fails closed."""
    with pytest.raises(MCPError, match="not advertised"):
        await register_mcp_tools(
            mock_mcp_client, mock_registry, allow_list=["test_tool", "ghost"]
        )
    mock_registry.register.assert_not_called()


@pytest.mark.asyncio
async def test_register_duplicate_advertised_name_fails_closed(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Ambiguous server definitions for an allow-listed name are rejected."""
    mock_mcp_client.list_tools.return_value = [
        {
            "name": "test_tool",
            "description": "First definition",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "test_tool",
            "description": "Second definition",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]

    with pytest.raises(MCPError, match="advertised more than once"):
        await register_mcp_tools(
            mock_mcp_client,
            mock_registry,
            allow_list=["test_tool"],
        )

    mock_registry.get.assert_not_called()
    mock_registry.register.assert_not_called()


@pytest.mark.asyncio
async def test_register_conflict_is_detected_before_registry_mutation(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Existing name conflicts are detected before registration starts."""
    mock_mcp_client.list_tools.return_value = [
        {"name": "first_tool", "inputSchema": {"type": "object"}},
        {"name": "second_tool", "inputSchema": {"type": "object"}},
    ]
    existing_tool = object()
    mock_registry.get.side_effect = lambda name: (
        existing_tool if name == "second_tool" else None
    )

    with pytest.raises(ValueError, match="already registered"):
        await register_mcp_tools(
            mock_mcp_client,
            mock_registry,
            allow_list=["first_tool", "second_tool"],
        )

    assert [call.args[0] for call in mock_registry.get.call_args_list] == [
        "first_tool",
        "second_tool",
    ]
    mock_registry.register.assert_not_called()


@pytest.mark.asyncio
async def test_register_discovery_failure_raises(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Discovery errors surface as MCPError — never a silent zero."""
    mock_mcp_client.list_tools.side_effect = ConnectionError("server gone")
    with pytest.raises(MCPError, match="discovery failed"):
        await register_mcp_tools(
            mock_mcp_client, mock_registry, allow_list=["test_tool"]
        )
    mock_registry.register.assert_not_called()


@pytest.mark.asyncio
async def test_register_empty_allow_list_raises(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Empty allow-lists are rejected — no automatic discovery (plan 08 §1.3)."""
    with pytest.raises(ValueError, match="allow_list"):
        await register_mcp_tools(mock_mcp_client, mock_registry, allow_list=[])
    mock_mcp_client.list_tools.assert_not_awaited()


@pytest.mark.asyncio
async def test_adapter_timeout_raises_tool_error(mock_mcp_client: AsyncMock) -> None:
    """A slow MCP server is a typed ToolError, not an unbounded wait."""

    async def _slow(name, args):  # noqa: ANN001, ANN202
        await asyncio.sleep(10)
        return MCPToolResult(is_error=False, content=[{"type": "text", "text": "late"}])

    mock_mcp_client.call_tool.side_effect = _slow
    adapter = MCPToolAdapter(
        client=mock_mcp_client,
        name="test_tool",
        description="slow",
        parameters_schema={},
        timeout_seconds=0.01,
    )
    with pytest.raises(ToolError, match="timed out"):
        await adapter.execute()


@pytest.mark.asyncio
async def test_adapter_oversize_result_raises_tool_error(
    mock_mcp_client: AsyncMock,
) -> None:
    """Results over max_result_bytes fail closed before reaching the model."""
    big = "x" * 1000
    mock_mcp_client.call_tool.return_value = MCPToolResult(
        is_error=False, content=[{"type": "text", "text": big}]
    )
    adapter = MCPToolAdapter(
        client=mock_mcp_client,
        name="test_tool",
        description="flooder",
        parameters_schema={},
        max_result_bytes=100,
    )
    with pytest.raises(ToolError, match="byte cap"):
        await adapter.execute()


@pytest.mark.asyncio
async def test_adapter_is_error_raises_tool_error(mock_mcp_client: AsyncMock) -> None:
    """is_error results surface as typed ToolError."""
    mock_mcp_client.call_tool.return_value = MCPToolResult(
        is_error=True, content=[{"type": "text", "text": "boom"}]
    )
    adapter = MCPToolAdapter(
        client=mock_mcp_client,
        name="test_tool",
        description="failing",
        parameters_schema={},
    )
    with pytest.raises(ToolError, match="failed"):
        await adapter.execute()


@pytest.mark.asyncio
async def test_adapter_hides_and_overrides_fixed_arguments(
    mock_mcp_client: AsyncMock,
) -> None:
    """Fixed server context is absent from the schema and wins at call time."""
    schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "workspace_id": {"type": "string"},
        },
        "required": ["query", "workspace_id"],
    }
    adapter = MCPToolAdapter(
        client=mock_mcp_client,
        name="workspace_search",
        description="Search the configured workspace",
        parameters_schema=schema,
        fixed_arguments={"workspace_id": "workspace-17"},
    )

    assert "workspace_id" not in adapter.parameters_schema["properties"]
    assert adapter.parameters_schema["required"] == ["query"]
    assert "workspace_id" in schema["properties"]
    assert schema["required"] == ["query", "workspace_id"]

    result = await adapter.execute(
        query="find this record", workspace_id="workspace-other"
    )

    assert result == "Tool response"
    mock_mcp_client.call_tool.assert_awaited_once_with(
        "workspace_search",
        {"query": "find this record", "workspace_id": "workspace-17"},
    )


@pytest.mark.asyncio
async def test_fixed_argument_values_are_isolated_from_mutation(
    mock_mcp_client: AsyncMock,
) -> None:
    """Scope values stay fixed despite caller or transport mutation."""
    configured_scope = {"workspace_id": {"slug": "workspace-17"}}
    captured_arguments: list[dict[str, Any]] = []

    async def mutate_arguments(name: str, arguments: dict[str, Any]) -> MCPToolResult:
        captured_arguments.append(deepcopy(arguments))
        arguments["workspace_id"]["slug"] = "changed-by-client"
        return MCPToolResult(
            is_error=False,
            content=[{"type": "text", "text": "Tool response"}],
        )

    mock_mcp_client.call_tool.side_effect = mutate_arguments
    adapter = MCPToolAdapter(
        client=mock_mcp_client,
        name="workspace_search",
        description="Search the configured workspace",
        parameters_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "workspace_id": {"type": "object"},
            },
            "required": ["query", "workspace_id"],
        },
        fixed_arguments=configured_scope,
    )
    configured_scope["workspace_id"]["slug"] = "changed-after-construction"

    assert await adapter.execute(query="first") == "Tool response"
    assert await adapter.execute(query="second") == "Tool response"
    assert captured_arguments == [
        {"query": "first", "workspace_id": {"slug": "workspace-17"}},
        {"query": "second", "workspace_id": {"slug": "workspace-17"}},
    ]


def test_adapter_rejects_fixed_argument_missing_from_schema(
    mock_mcp_client: AsyncMock,
) -> None:
    """A changed upstream schema fails closed instead of dropping scoping."""
    with pytest.raises(ValueError, match="declared MCP input properties"):
        MCPToolAdapter(
            client=mock_mcp_client,
            name="workspace_search",
            description="Explore",
            parameters_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            fixed_arguments={"workspace_id": "workspace-17"},
        )


@pytest.mark.asyncio
async def test_register_mcp_tools_injects_fixed_arguments(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """The discovery helper supports fixed context without exposing it."""
    mock_mcp_client.list_tools.return_value = [
        {
            "name": "workspace_search",
            "description": "Explore",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "workspace_id": {"type": "string"},
                },
                "required": ["query", "workspace_id"],
            },
        }
    ]
    count = await register_mcp_tools(
        mock_mcp_client,
        mock_registry,
        allow_list=["workspace_search"],
        fixed_arguments={"workspace_search": {"workspace_id": "workspace-17"}},
    )

    assert count == 1
    registered = mock_registry.register.call_args[0][0]
    assert "workspace_id" not in registered.parameters_schema["properties"]
    assert registered.parameters_schema["required"] == ["query"]
    result = await registered.execute(
        query="find this record", workspace_id="workspace-other"
    )
    assert result == "Tool response"
    mock_mcp_client.call_tool.assert_awaited_once_with(
        "workspace_search",
        {"query": "find this record", "workspace_id": "workspace-17"},
    )


@pytest.mark.asyncio
async def test_register_rejects_fixed_arguments_for_unallowlisted_tool(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Fixed argument configuration cannot bypass the tool allow-list."""
    with pytest.raises(ValueError, match="allow-listed tools"):
        await register_mcp_tools(
            mock_mcp_client,
            mock_registry,
            allow_list=["test_tool"],
            fixed_arguments={"unlisted_tool": {"workspace_id": "workspace-17"}},
        )

    mock_mcp_client.list_tools.assert_not_awaited()
    mock_registry.register.assert_not_called()


def test_adapter_rejects_malformed_schema_for_fixed_arguments(
    mock_mcp_client: AsyncMock,
) -> None:
    """A malformed schema cannot make server-side scoping silently ineffective."""
    with pytest.raises(TypeError, match="properties object"):
        MCPToolAdapter(
            client=mock_mcp_client,
            name="test_tool",
            description="bad properties",
            parameters_schema={"type": "object", "properties": []},
            fixed_arguments={"scope": "trusted"},
        )

    with pytest.raises(TypeError, match="required field"):
        MCPToolAdapter(
            client=mock_mcp_client,
            name="test_tool",
            description="bad required list",
            parameters_schema={
                "type": "object",
                "properties": {"scope": {"type": "string"}},
                "required": "scope",
            },
            fixed_arguments={"scope": "trusted"},
        )


@pytest.mark.asyncio
async def test_register_validates_all_fixed_schemas_before_registration(
    mock_mcp_client: AsyncMock,
    mock_registry: MagicMock,
) -> None:
    """Schema drift on any configured tool leaves the registry untouched."""
    mock_mcp_client.list_tools.return_value = [
        {
            "name": "first_tool",
            "inputSchema": {
                "type": "object",
                "properties": {"scope": {"type": "string"}},
            },
        },
        {
            "name": "second_tool",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        },
    ]

    with pytest.raises(ValueError, match="declared MCP input properties"):
        await register_mcp_tools(
            mock_mcp_client,
            mock_registry,
            allow_list=["first_tool", "second_tool"],
            fixed_arguments={
                "first_tool": {"scope": "trusted"},
                "second_tool": {"scope": "trusted"},
            },
        )

    mock_registry.register.assert_not_called()
