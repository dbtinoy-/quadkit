"""Adapter for consuming MCP tools as Quadkit agent tools.

Registration is **fail-closed** (plan 05 §4 decisions, plan 08 §1.3): the
caller must pass an explicit, non-empty ``allow_list``; only those tools
register; an allow-listed tool the server did not advertise, or any
discovery/registration failure, raises instead of silently registering
nothing.  Per-call ``timeout_seconds`` and ``max_result_bytes`` bound every
invocation — a slow server or a flooding result is a typed ``ToolError``,
not an unbounded read. Trusted ``fixed_arguments`` can pin server-side scope
while hiding and overriding those arguments at the MCP boundary.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from quadkit.ai.mcp.exceptions import MCPError
from quadkit.contracts.ai.agents import ToolError
from quadkit.logging import (
    get_logger,
)
from quadkit.serialization import dumps_str

if TYPE_CHECKING:
    from collections.abc import Sequence

    from quadkit.ai.mcp.client.core import MCPClient
    from quadkit.contracts.ai.agents import ToolRegistryProtocol

logger = get_logger(__name__)

__all__ = ["MCPToolAdapter", "register_mcp_tools"]

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RESULT_BYTES = 65_536


def _hide_fixed_arguments(
    parameters_schema: dict[str, Any],
    fixed_arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Remove server-bound arguments from the schema advertised to the agent."""
    if not fixed_arguments:
        return parameters_schema

    properties = parameters_schema.get("properties")
    if not isinstance(properties, dict):
        raise TypeError(
            "fixed_arguments require an MCP input schema with a properties object"
        )
    missing = [name for name in fixed_arguments if name not in properties]
    if missing:
        raise ValueError(
            "fixed_arguments must name declared MCP input properties: "
            + ", ".join(missing)
        )

    scoped_schema = {
        **parameters_schema,
        "properties": {
            name: value
            for name, value in properties.items()
            if name not in fixed_arguments
        },
    }
    if "required" in parameters_schema:
        required = parameters_schema["required"]
        if not isinstance(required, list):
            raise TypeError("MCP input schema required field must be a list")
        scoped_schema["required"] = [
            name for name in required if name not in fixed_arguments
        ]
    return scoped_schema


class MCPToolAdapter:
    """Adapter that wraps an MCP tool into a Quadkit ToolProtocol.

    Allows Quadkit agents to natively invoke tools hosted on an
    external MCP server, bounded by a per-tool timeout and a result
    size cap.
    """

    def __init__(
        self,
        client: MCPClient,
        name: str,
        description: str,
        parameters_schema: dict[str, Any],
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
        fixed_arguments: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize the MCP tool adapter.

        Args:
            client: The MCP client connected to the server.
            name: The tool name.
            description: The tool description.
            parameters_schema: The JSON Schema for the tool parameters.
            timeout_seconds: Per-invocation timeout bound.
            max_result_bytes: Serialized result size cap; over-cap raises
                ``ToolError`` (fail-closed — the result never reaches the
                model).
            fixed_arguments: Trusted arguments injected on every call. Their
                matching schema properties are hidden from the agent, and the
                configured values override any same-named call arguments. The
                mapping is snapshotted at construction and copied per call, so
                nested mutable values cannot drift through caller/client mutation.
                Do not share a scope-specific adapter across callers needing
                different tenant or project context.

        Raises:
            ValueError: If a fixed argument is absent from the MCP input schema.
            TypeError: If the schema's ``properties`` or ``required`` shape is invalid.
        """
        self._client = client
        self._name = name
        self._description = description
        self._fixed_arguments = deepcopy(dict(fixed_arguments or {}))
        self._parameters_schema = _hide_fixed_arguments(
            parameters_schema,
            self._fixed_arguments,
        )
        self._timeout_seconds = timeout_seconds
        self._max_result_bytes = max_result_bytes

    @property
    def name(self) -> str:
        """Unique tool identifier."""
        return self._name

    @property
    def description(self) -> str:
        """Human-readable description for the LLM."""
        return self._description

    @property
    def parameters_schema(self) -> dict[str, Any]:
        """JSON Schema describing the tool's parameters."""
        return self._parameters_schema

    async def execute(self, **kwargs: Any) -> Any:
        """Execute the tool via the MCP client under timeout and size bounds."""
        logger.debug("mcp_tool_executing", tool=self._name)
        try:
            arguments = {**kwargs, **deepcopy(self._fixed_arguments)}
            result = await asyncio.wait_for(
                self._client.call_tool(self._name, arguments),
                timeout=self._timeout_seconds,
            )
        except TimeoutError as exc:
            raise ToolError(
                f"MCP tool {self._name} timed out after {self._timeout_seconds}s"
            ) from exc

        # Determine if it's an error result
        if result.is_error:
            # Raise so the agent executor surfaces a typed tool failure.
            raise ToolError(f"MCP tool {self._name} failed: {result.content}")

        if not result.content:
            return None

        size = len(dumps_str(result.content).encode("utf-8"))
        if size > self._max_result_bytes:
            raise ToolError(
                f"MCP tool {self._name} result is {size} bytes, over the "
                f"{self._max_result_bytes}-byte cap"
            )

        # Parse content from MCPToolResult into a native string or format
        if len(result.content) == 1 and result.content[0].get("type") == "text":
            return result.content[0].get("text")

        return result.content


async def register_mcp_tools(
    client: MCPClient,
    registry: ToolRegistryProtocol,
    *,
    allow_list: Sequence[str],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
    fixed_arguments: Mapping[str, Mapping[str, Any]] | None = None,
    module_class: type | None = None,
) -> int:
    """Discover tools from an MCP server and register the allow-listed ones.

    Fail-closed (plan 08 §1.3): no automatic discovery reaches the
    registry — only names in *allow_list* register, and the contract is
    validated against what the server actually advertises.

    Args:
        client: The MCP client (must be initialized/started).
        registry: The tool registry to populate.
        allow_list: Explicit tool names to register; must be non-empty.
        timeout_seconds: Per-invocation timeout bound for each adapter.
        max_result_bytes: Serialized result size cap for each adapter.
        fixed_arguments: Trusted server-side arguments keyed by tool name.
            Their schema properties are hidden from the agent, and configured
            values override same-named arguments supplied at execution time.
        module_class: Optional module class to bind the tools to.

    Returns:
        Number of distinct allow-listed tools registered.

    Raises:
        ValueError: If *allow_list* is empty, fixed arguments target a tool
            outside the allow-list, a fixed argument is absent from its schema,
            or a tool name is already present in the registry.
        MCPError: If discovery fails, an allow-listed tool is absent, or the
            server advertises an allow-listed name more than once.
    """
    if not allow_list:
        raise ValueError(
            "allow_list must be non-empty: MCP tool import is explicit "
            "allow-listing only (plan 08 §1.3, no automatic discovery)"
        )
    wanted = list(dict.fromkeys(allow_list))  # order-preserving dedupe
    fixed_by_tool = dict(fixed_arguments or {})
    unexpected_fixed_tools = [name for name in fixed_by_tool if name not in wanted]
    if unexpected_fixed_tools:
        raise ValueError(
            "fixed_arguments may only target allow-listed tools: "
            + ", ".join(unexpected_fixed_tools)
        )

    try:
        tools = await client.list_tools()
    except Exception as exc:  # noqa: BLE001 — discovery failure must surface
        logger.error(
            "mcp_tools_discovery_failed",
            error_type=type(exc).__name__,
        )
        raise MCPError(
            f"MCP tool discovery failed for {len(wanted)} allow-listed "
            f"tools: {type(exc).__name__}"
        ) from exc

    advertised: dict[str, dict[str, Any]] = {}
    wanted_names = set(wanted)
    duplicate_allow_listed_names: set[str] = set()
    for tool in tools:
        name = tool.get("name")
        if isinstance(name, str):
            if name in advertised and name in wanted_names:
                duplicate_allow_listed_names.add(name)
            advertised[name] = tool
    if duplicate_allow_listed_names:
        duplicates = sorted(duplicate_allow_listed_names)
        logger.error("mcp_tools_duplicate_allow_list_names", duplicates=duplicates)
        raise MCPError(
            "allow-listed MCP tool names advertised more than once: "
            + ", ".join(duplicates)
        )

    missing = [name for name in wanted if name not in advertised]
    if missing:
        logger.error(
            "mcp_tools_allow_list_unsatisfied",
            missing=missing,
            advertised=sorted(advertised),
        )
        raise MCPError(
            "allow-listed MCP tools not advertised by the server: "
            + ", ".join(sorted(missing))
        )

    adapters = [
        MCPToolAdapter(
            client=client,
            name=name,
            description=advertised[name].get("description", "") or "",
            parameters_schema=advertised[name].get("inputSchema", {}),
            timeout_seconds=timeout_seconds,
            max_result_bytes=max_result_bytes,
            fixed_arguments=fixed_by_tool.get(name),
        )
        for name in wanted
    ]
    conflicts = [
        adapter.name for adapter in adapters if registry.get(adapter.name) is not None
    ]
    if conflicts:
        raise ValueError(
            "MCP tools already registered in the agent registry: "
            + ", ".join(conflicts)
        )

    for adapter in adapters:
        registry.register(adapter, module_class=module_class)

    count = len(adapters)
    logger.info(
        "mcp_tools_registered",
        count=count,
        server=getattr(client, "_server_name", "unknown"),
    )
    return count
