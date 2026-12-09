"""MCP outages remain failed services inside a live agent turn."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx2
import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import ApprovalRequired, CallDeferred, ModelRetry, ToolFailed
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage

from app.agents import mcp

pytestmark = pytest.mark.anyio


def _context() -> RunContext[None]:
    return RunContext(deps=None, model=TestModel(), usage=RunUsage())


@pytest.mark.parametrize("origin", ["fresh", "cached", "platform"])
async def test_an_unavailable_binding_cannot_abort_an_unrelated_turn(
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    monkeypatch.setattr(mcp, "_answered", {})
    monkeypatch.setattr(mcp, "probe_mcp_server", AsyncMock(return_value=[]))
    inner = FunctionToolset(instructions="Service instructions")
    enter = AsyncMock(side_effect=ConnectionError("private transport details"))
    monkeypatch.setattr(inner, "__aenter__", enter)
    monkeypatch.setattr(mcp, "_make_toolset", lambda _spec, **_: inner)
    spec = mcp.McpServerSpec(
        name="service", url="https://example.com/mcp", in_process=origin == "platform"
    )
    if origin == "cached":
        await mcp.build_mcp_toolsets([spec])
    [guard] = await mcp.build_mcp_toolsets([spec])
    seen: list[str | None] = []

    def answer(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(info.instructions)
        return ModelResponse(parts=[TextPart("The rest of the answer still works.")])

    result = await Agent(FunctionModel(answer), toolsets=[guard]).run("Hello")
    assert result.output == "The rest of the answer still works."
    assert enter.await_count == 2
    assert seen[0] is not None and "service server is not available this turn" in seen[0]
    assert "private transport details" not in seen[0]


async def test_initialization_retries_once_and_closes_the_recovered_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner = FunctionToolset()
    enter = AsyncMock(side_effect=[ConnectionError("temporary"), inner])
    leave = AsyncMock(return_value=None)
    monkeypatch.setattr(inner, "__aenter__", enter)
    monkeypatch.setattr(inner, "__aexit__", leave)
    guard = mcp.ResilientMcpToolset(inner, name="service")
    async with guard:
        assert not guard.down
    assert enter.await_count == 2
    leave.assert_awaited_once()


@pytest.mark.parametrize("stage", ["get_tools", "get_instructions"])
async def test_failed_discovery_is_briefed_and_nested_contexts_still_close(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    inner = FunctionToolset()
    leave = AsyncMock(return_value=None)
    monkeypatch.setattr(inner, stage, AsyncMock(side_effect=TimeoutError("private details")))
    monkeypatch.setattr(inner, "__aexit__", leave)
    guard = mcp.ResilientMcpToolset(inner, name="service")
    async with guard:
        if stage == "get_tools":
            assert await guard.get_tools(_context()) == {}
        else:
            assert "not available" in str(await guard.get_instructions(_context()))
        async with guard:
            assert await guard.get_tools(_context()) == {}
            assert "not available" in str(await guard.get_instructions(_context()))
        leave.assert_not_awaited()
    leave.assert_awaited_once()


async def test_an_uncertain_write_is_a_failed_tool_result_and_is_never_replayed() -> None:
    calls: list[str] = []

    def remote_write() -> str:
        calls.append("accepted")
        raise ConnectionError("secret remote response lost")

    inner = FunctionToolset(tools=[remote_write])
    guard = mcp.ResilientMcpToolset(inner, name="service")
    steps = 0
    seen: list[str] = []

    def answer(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        nonlocal steps
        steps += 1
        seen.append(str(messages))
        if steps == 1:
            return ModelResponse(parts=[ToolCallPart("remote_write", {})])
        return ModelResponse(parts=[TextPart("The request outcome is unknown.")])

    result = await Agent(FunctionModel(answer), toolsets=[guard]).run("Write once")
    assert result.output == "The request outcome is unknown."
    assert calls == ["accepted"]
    assert "outcome is unknown" in seen[-1]
    assert "secret remote response lost" not in seen[-1]


@pytest.mark.parametrize(
    "signal",
    [ApprovalRequired(), CallDeferred(), ModelRetry("correct input"), ToolFailed("refused")],
)
async def test_tool_control_signals_are_preserved(signal: Exception) -> None:
    def operation() -> str:
        raise signal

    guard = mcp.ResilientMcpToolset(FunctionToolset(tools=[operation]), name="service")
    async with guard:
        tools = await guard.get_tools(_context())
        with pytest.raises(type(signal)):
            await guard.call_tool("operation", {}, _context(), tools["operation"])
    assert not guard.down


@pytest.mark.parametrize(
    "stage", ["__aenter__", "__aexit__", "get_tools", "get_instructions", "call_tool"]
)
@pytest.mark.parametrize("grouped", [False, True])
async def test_cancellation_is_preserved_at_every_mcp_boundary(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    grouped: bool,
) -> None:
    def operation() -> str:
        return "ok"

    inner = FunctionToolset(tools=[operation])
    guard = mcp.ResilientMcpToolset(inner, name="service")
    error = (
        BaseExceptionGroup("cancelled", [asyncio.CancelledError()])
        if grouped
        else asyncio.CancelledError()
    )
    failure = AsyncMock(side_effect=error)
    if stage == "__aenter__":
        monkeypatch.setattr(inner, stage, failure)
        with pytest.raises(type(error)):
            await guard.__aenter__()
    elif stage == "__aexit__":
        await guard.__aenter__()
        monkeypatch.setattr(inner, stage, failure)
        with pytest.raises(type(error)):
            await guard.__aexit__(None, None, None)
    else:
        async with guard:
            tools = await guard.get_tools(_context())
            monkeypatch.setattr(inner, stage, failure)
            with pytest.raises(type(error)):
                if stage == "get_tools":
                    await guard.get_tools(_context())
                elif stage == "get_instructions":
                    await guard.get_instructions(_context())
                else:
                    await guard.call_tool("operation", {}, _context(), tools["operation"])
    failure.assert_awaited_once()
    assert not guard.down


async def test_a_disconnect_failure_does_not_replace_a_completed_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner = FunctionToolset()
    monkeypatch.setattr(inner, "__aexit__", AsyncMock(side_effect=ConnectionError("disconnect")))
    guard = mcp.ResilientMcpToolset(inner, name="service")

    def answer(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("The answer is complete.")])

    result = await Agent(FunctionModel(answer), toolsets=[guard]).run("Hello")
    assert result.output == "The answer is complete."
    assert guard.down


# --- A server that refuses: 401, 403 or 429 ---------------------------------------


def _fake_server(monkeypatch: pytest.MonkeyPatch, *, call: httpx2.Response) -> list[str]:
    """Route FastMCP's client to an MCP server that answers `tools/call` with *call*.

    The client is built as FastMCP builds it - with the toolset's `auth` - so a
    test passing through here proves the refusal observer is on the run's path.
    """
    import fastmcp.client.transports.http as http

    methods: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":
            return httpx2.Response(405)
        message = json.loads(request.content)
        methods.append(message["method"])
        if "id" not in message:
            return httpx2.Response(202)
        if message["method"] == "tools/call":
            return call
        result: dict[str, object] = (
            {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
            if message["method"] == "initialize"
            else {"tools": [{"name": "stock", "inputSchema": {"type": "object"}}]}
        )
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    def client(*, headers=None, timeout=None, auth=None) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            headers=headers, timeout=timeout, auth=auth, transport=httpx2.MockTransport(answer)
        )

    monkeypatch.setattr(http, "create_mcp_http_client", client)
    return methods


async def _call_stock(monkeypatch: pytest.MonkeyPatch, call: httpx2.Response) -> BaseException:
    monkeypatch.setattr(mcp, "_answered", {})
    monkeypatch.setattr(mcp, "probe_mcp_server", AsyncMock(return_value=[]))
    methods = _fake_server(monkeypatch, call=call)
    spec = mcp.McpServerSpec(
        name="thg", url="https://example.com/mcp", headers={"Authorization": "Bearer secret-x"}
    )
    [guard] = await mcp.build_mcp_toolsets([spec])
    ctx = _context()
    async with guard:
        tools = await guard.get_tools(ctx)
        name = next(iter(tools))
        with pytest.raises((ToolFailed, ModelRetry)) as raised:
            await guard.call_tool(name, {}, ctx, tools[name])
    assert "tools/call" in methods
    return raised.value


async def test_a_rate_limited_call_says_how_long_to_wait_instead_of_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = await _call_stock(
        monkeypatch, httpx2.Response(429, headers={"Retry-After": "12"}, json={"error": "slow"})
    )

    # A ModelRetry here would spend the tool's attempt and end the run on the next refusal.
    assert isinstance(error, ToolFailed)
    assert "limiting how often it may be called (HTTP 429)" in str(error)
    assert "try again in 12 seconds" in str(error)
    assert "secret-x" not in str(error)


async def test_a_refused_credential_says_to_replace_it_not_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = await _call_stock(monkeypatch, httpx2.Response(401, json={"error": "no"}))

    assert isinstance(error, ToolFailed)
    assert "refused this agent's credential (HTTP 401)" in str(error)
    assert "trying again will not help" in str(error)


async def test_a_protocol_error_that_is_no_refusal_is_still_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = await _call_stock(monkeypatch, httpx2.Response(500, text="down"))

    assert isinstance(error, ModelRetry)


async def test_a_transport_failure_after_a_refusal_names_the_refusal() -> None:
    refusals = mcp._RefusalSeen()
    inner = FunctionToolset()

    async def refused(*_args: object) -> object:
        refusals.note(httpx2.Response(403))
        raise ConnectionError("closed")

    guard = mcp.ResilientMcpToolset(inner, name="thg", refusals=refusals)
    guard.wrapped.call_tool = refused  # ty: ignore[invalid-assignment]

    with pytest.raises(ToolFailed, match=r"refused this agent's credential \(HTTP 403\)"):
        await guard.call_tool("stock", {}, _context(), AsyncMock())
    assert guard.down


async def test_a_server_refused_at_the_start_is_briefed_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusals = mcp._RefusalSeen()
    refusals.note(httpx2.Response(429))
    inner = FunctionToolset()
    monkeypatch.setattr(inner, "__aenter__", AsyncMock(side_effect=ConnectionError("refused")))
    guard = mcp.ResilientMcpToolset(inner, name="thg", refusals=refusals)

    async with guard:
        briefing = await guard.get_instructions(_context())

    assert isinstance(briefing, str)
    assert "limiting how often it may be called (HTTP 429)" in briefing
    assert "try again in a minute" in briefing


async def test_a_refused_probe_is_remembered_for_the_briefing_until_it_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "_answered", {})
    monkeypatch.setattr(mcp, "_refused", {})
    spec = mcp.McpServerSpec(name="thg", url="https://example.com/mcp")
    refusal = mcp.McpHttpRefused(401, None)
    probe_failure = mcp.McpProbeError(str(refusal))
    probe_failure.__cause__ = BaseExceptionGroup("task group", [refusal])
    monkeypatch.setattr(mcp, "probe_mcp_server", AsyncMock(side_effect=probe_failure))

    [(_, toolset)] = await mcp.probe_toolsets([spec])

    assert toolset is None
    remembered = mcp.probe_refusal(spec)
    assert remembered is not None and remembered.status == 401
    briefing = mcp.unreachable_briefing("thg", binding="shared", refusal=remembered)
    assert "refused this agent's credential (HTTP 401)" in briefing

    monkeypatch.setattr(mcp, "probe_mcp_server", AsyncMock(side_effect=TimeoutError()))
    await mcp.probe_toolsets([spec])
    assert mcp.probe_refusal(spec) is None

    monkeypatch.setattr(mcp, "_refused", {mcp._answer_key(spec): mcp.McpHttpRefused(429, 5)})
    monkeypatch.setattr(mcp, "probe_mcp_server", AsyncMock(return_value=[]))
    await mcp.probe_toolsets([spec])
    assert mcp.probe_refusal(spec) is None


async def test_a_success_clears_the_refusal_it_follows() -> None:
    refusals = mcp._RefusalSeen()
    async with httpx2.AsyncClient(
        auth=refusals,
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(429 if request.url.path == "/busy" else 200)
        ),
    ) as client:
        await client.get("https://example.com/busy")
        assert refusals.status == 429 and refusals.seen == 1
        await client.get("https://example.com/fine")

    assert refusals.refused() is None
    assert refusals.seen == 1


def test_no_refusal_is_found_behind_an_unrelated_error() -> None:
    assert mcp.http_refusal(BaseExceptionGroup("task group", [ValueError("x")])) is None
