"""Security regression tests for MCP server auth boundaries."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from quadkit.ai.mcp.server import MCPServer
from quadkit.ai.mcp.server.handlers import PromptHandler, ResourceHandler, ToolHandler


class _AllowAllAuthorizer:
    async def authorize(self, method: str, params: dict, client_info: dict) -> bool:
        return True


class _DenyAllAuthorizer:
    async def authorize(self, method: str, params: dict, client_info: dict) -> bool:
        return False


async def _initialize(server: MCPServer) -> None:
    response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "test-client"}},
        }
    )
    assert response is not None
    assert "result" in response


@pytest.mark.asyncio
async def test_default_deny_when_no_authorizer() -> None:
    """Post-init requests are denied unless explicitly allowed."""
    server = MCPServer(name="test", tool_handler=ToolHandler(None))

    await _initialize(server)

    response = await server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )

    assert response is not None
    assert response["error"]["code"] == -32000
    assert response["error"]["message"] == "Request not authorized"


@pytest.mark.asyncio
async def test_allow_unauthenticated_opt_in() -> None:
    """Explicit opt-in allows requests without an authorizer."""
    server = MCPServer(
        name="test",
        tool_handler=ToolHandler(None),
        allow_unauthenticated=True,
    )

    await _initialize(server)

    response = await server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )

    assert response is not None
    assert "result" in response
    assert response["result"] == {"tools": []}


@pytest.mark.asyncio
async def test_authorizer_can_deny_request() -> None:
    """Authorizer denial is enforced for non-handshake methods."""
    server = MCPServer(
        name="test",
        tool_handler=ToolHandler(None),
        authorizer=_DenyAllAuthorizer(),
    )

    await _initialize(server)

    response = await server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )

    assert response is not None
    assert response["error"]["code"] == -32000
    assert response["error"]["message"] == "Request not authorized"


@pytest.mark.asyncio
async def test_authorizer_can_allow_request() -> None:
    """Authorizer allow decision permits dispatch."""
    server = MCPServer(
        name="test",
        tool_handler=ToolHandler(None),
        authorizer=_AllowAllAuthorizer(),
    )

    await _initialize(server)

    response = await server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )

    assert response is not None
    assert response["result"] == {"tools": []}


@pytest.mark.asyncio
async def test_pre_init_methods_allowed_without_auth() -> None:
    """Handshake/ping methods remain available before initialization/authz."""
    server = MCPServer(name="test", tool_handler=ToolHandler(None))

    ping = await server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert ping is not None
    assert ping["result"] == {}


class _LeakyToolHandler:
    async def list_tools(self):
        raise RuntimeError("sk-secret-api-key-12345")

    async def call_tool(self, name: str, arguments: dict | None = None):
        raise RuntimeError("password=hunter2")


@pytest.mark.asyncio
async def test_handler_errors_do_not_leak_exception_messages() -> None:
    """Internal handler failures must not expose raw exception messages."""
    server = MCPServer(
        name="test",
        tool_handler=_LeakyToolHandler(),
        allow_unauthenticated=True,
    )
    await _initialize(server)

    list_response = await server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    call_response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "any", "arguments": {}},
        }
    )

    for response in (list_response, call_response):
        assert response is not None
        message = response["error"]["message"]
        assert "sk-secret-api-key-12345" not in message
        assert "hunter2" not in message
        assert "RuntimeError" in message


@pytest.mark.asyncio
async def test_tool_handler_logs_do_not_include_arguments_or_results() -> None:
    """Tool handler audit logs must not leak arguments or result payloads."""
    secret_arg = "authorization=Bearer super-secret-token"
    secret_result = "private-result-body"

    provider = AsyncMock()
    provider.call_tool.return_value = {
        "content": [{"type": "text", "text": secret_result}]
    }
    handler = ToolHandler(tool_provider=provider)

    with patch("quadkit.ai.mcp.server.handlers.tools.logger") as mock_logger:
        ok = await handler.call_tool("safe_tool", {"input": secret_arg})
        assert ok.is_ok()

        provider.call_tool.side_effect = RuntimeError("boom")
        err = await handler.call_tool("safe_tool", {"input": secret_arg})
        assert err.is_err()

    for call in [*mock_logger.info.call_args_list, *mock_logger.error.call_args_list]:
        rendered = " ".join(str(part) for part in (*call.args, *call.kwargs.values()))
        assert secret_arg not in rendered
        assert secret_result not in rendered
        assert "super-secret-token" not in rendered
        assert "private-result-body" not in rendered


@pytest.mark.asyncio
async def test_prompt_handler_logs_do_not_include_arguments_or_results() -> None:
    secret_arg = "api_key=super-secret-token"
    secret_result = "private-prompt-body"

    provider = AsyncMock()
    provider.get_prompt.return_value = {"messages": [{"content": secret_result}]}
    handler = PromptHandler(prompt_provider=provider)

    with patch("quadkit.ai.mcp.server.handlers.prompts.logger") as mock_logger:
        ok = await handler.get_prompt("safe_prompt", {"input": secret_arg})
        assert ok.is_ok()

        provider.get_prompt.side_effect = RuntimeError("boom")
        err = await handler.get_prompt("safe_prompt", {"input": secret_arg})
        assert err.is_err()

    for call in [*mock_logger.info.call_args_list, *mock_logger.error.call_args_list]:
        rendered = " ".join(str(part) for part in (*call.args, *call.kwargs.values()))
        assert secret_arg not in rendered
        assert secret_result not in rendered
        assert "super-secret-token" not in rendered
        assert "private-prompt-body" not in rendered


@pytest.mark.asyncio
async def test_resource_handler_logs_redact_uri_and_omit_contents() -> None:
    secret_uri = (
        "https://user:pass@example.com/private/path?token=super-secret-token#frag"
    )
    secret_result = "private-resource-body"

    provider = AsyncMock()
    provider.read_resource.return_value = {"uri": secret_uri, "text": secret_result}
    handler = ResourceHandler(resource_provider=provider)

    with patch("quadkit.ai.mcp.server.handlers.resources.logger") as mock_logger:
        ok = await handler.read_resource(secret_uri)
        assert ok.is_ok()

        provider.read_resource.side_effect = RuntimeError("boom")
        err = await handler.read_resource(secret_uri)
        assert err.is_err()

    for call in [*mock_logger.info.call_args_list, *mock_logger.error.call_args_list]:
        rendered = " ".join(str(part) for part in (*call.args, *call.kwargs.values()))
        assert "super-secret-token" not in rendered
        assert "private-resource-body" not in rendered
        assert "user:pass@" not in rendered
        assert "token=" not in rendered
        assert "#frag" not in rendered


class _FakeOk:
    def __init__(self, value):
        self._v = value

    def is_ok(self):
        return True

    def is_err(self):
        return False

    def unwrap(self):
        return self._v


class _FakeErr:
    def __init__(self, e):
        self._e = e

    def is_ok(self):
        return False

    def is_err(self):
        return True

    def unwrap_err(self):
        return self._e


class _FakeCompletion:
    text = "sensitive-completion-body"
    model = "test-model"
    finish_reason = "end_turn"


class _FakeLLM:
    def __init__(self, result):
        self._result = result

    async def complete(self, messages, max_tokens=1024, **kwargs):
        return self._result


@pytest.mark.asyncio
async def test_sampling_handler_logs_and_errors_do_not_leak_content_or_secrets() -> (
    None
):
    """Sampling handler must not leak prompt/completion content or raw errors."""
    from quadkit.ai.mcp.server.handlers.sampling import SamplingHandler

    secret_prompt = "api_key=super-secret-token"
    secret_error = "provider leaked sk-secret-api-key-12345"

    # success path
    llm_ok = _FakeLLM(_FakeOk(_FakeCompletion()))
    handler = SamplingHandler(llm=llm_ok)
    with patch("quadkit.ai.mcp.server.handlers.sampling.logger") as mock_logger:
        res = await handler.create_message(
            messages=[
                {"role": "user", "content": {"type": "text", "text": secret_prompt}}
            ]
        )
        assert res.is_ok()

    for call in [*mock_logger.info.call_args_list, *mock_logger.error.call_args_list]:
        rendered = " ".join(str(part) for part in (*call.args, *call.kwargs.values()))
        assert secret_prompt not in rendered
        assert "super-secret-token" not in rendered
        assert "sensitive-completion-body" not in rendered

    # error path
    llm_err = _FakeLLM(_FakeErr(RuntimeError(secret_error)))
    handler = SamplingHandler(llm=llm_err)
    with patch("quadkit.ai.mcp.server.handlers.sampling.logger") as mock_logger:
        res = await handler.create_message(
            messages=[
                {"role": "user", "content": {"type": "text", "text": secret_prompt}}
            ]
        )
        assert res.is_err()
        err = res.unwrap_err()
        msg = str(getattr(err, "message", err))
        assert "sk-secret-api-key-12345" not in msg
        assert "super-secret-token" not in msg
        assert "RuntimeError" in msg

    for call in [*mock_logger.info.call_args_list, *mock_logger.error.call_args_list]:
        rendered = " ".join(str(part) for part in (*call.args, *call.kwargs.values()))
        assert secret_prompt not in rendered
        assert secret_error not in rendered
        assert "super-secret-token" not in rendered
        assert "sk-secret-api-key-12345" not in rendered
