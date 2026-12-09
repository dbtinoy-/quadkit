"""Shared tool-argument failure contract for connectors.

Handlers coerce untrusted ``arguments`` dicts (``int(...)``, ``float(...)``,
``.startswith(...)``). A malformed value raises ``ValueError``/``TypeError``/
``AttributeError``/``KeyError`` — without this guard those propagate past
``call_tool`` and surface as opaque protocol errors (or raw tracebacks to
direct callers) instead of proper MCP tool-error results.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import ParamSpec

from quadkit.ai.mcp.types import MCPToolResult
from quadkit.contracts.mcp.exceptions import MCPToolCallError
from quadkit.logging import safe_error_type

P = ParamSpec("P")


def guard_tool_args(
    fn: Callable[P, Awaitable[MCPToolResult]],
) -> Callable[P, Awaitable[MCPToolResult]]:
    """Convert argument-shape failures into tool-error results.

    Typed :class:`MCPToolCallError` (unknown tool, security refusal) still
    propagates — it is a deliberate protocol-level signal. Anything else
    unexpected also propagates to the tested server redaction boundary.
    """

    @wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> MCPToolResult:
        try:
            return await fn(*args, **kwargs)
        except MCPToolCallError:
            raise
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            return MCPToolResult.error(
                f"Invalid tool arguments ({safe_error_type(exc)})"
            )

    return wrapper
