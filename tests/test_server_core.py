"""Tests for server_core middleware behavior.

Focus (CDI-1167): the clear-sentinel used to clear a deadline / start date must
survive ``ClientCompatibilityMiddleware.on_call_tool`` so the clear is not
silently swallowed before reaching the tool handler.
"""

import time
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP

from things_mcp.server_core import TASK_ID_TOOLS, ClientCompatibilityMiddleware

pytestmark = [pytest.mark.unit]


class _FakeMessage:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


async def _call(middleware, name, arguments):
    """Drive on_call_tool, capturing the arguments seen by the inner handler."""
    captured = {}
    context = SimpleNamespace(message=_FakeMessage(name, arguments))

    async def call_next(ctx):
        # Snapshot what survived the middleware sanitization.
        captured["args"] = dict(ctx.message.arguments)
        return "ok"

    result = await middleware.on_call_tool(context, call_next)
    return result, captured


@pytest.mark.asyncio
async def test_non_empty_clear_sentinel_survives_middleware():
    """A non-empty sentinel (the documented clear value) reaches the handler.

    The middleware strips only explicit nulls (which mean "not provided"), so a
    non-empty sentinel such as "none" must pass through untouched.
    """
    mw = ClientCompatibilityMiddleware()
    result, captured = await _call(
        mw, "modify-task", {"task_id": "abc", "deadline": "none", "when": "clear"}
    )
    assert result == "ok"
    assert captured["args"]["deadline"] == "none"
    assert captured["args"]["when"] == "clear"


@pytest.mark.asyncio
async def test_null_optional_is_stripped():
    """Explicit nulls (n8n behavior) are stripped — they mean 'not provided'."""
    mw = ClientCompatibilityMiddleware()
    _, captured = await _call(mw, "modify-task", {"task_id": "abc", "deadline": None})
    assert "deadline" not in captured["args"]
    assert captured["args"]["task_id"] == "abc"


@pytest.mark.asyncio
async def test_n8n_extra_params_stripped_but_sentinel_kept():
    mw = ClientCompatibilityMiddleware()
    _, captured = await _call(
        mw,
        "modify-task",
        {"task_id": "abc", "deadline": "none", "toolCallId": "x", "sessionId": "y"},
    )
    assert "toolCallId" not in captured["args"]
    assert "sessionId" not in captured["args"]
    # The clear-sentinel is preserved alongside the n8n-param strip.
    assert captured["args"]["deadline"] == "none"


@pytest.mark.parametrize(
    ("tool", "sent", "seen"),
    [
        (
            "modify-task",
            {"id": "A", "when": "today"},
            {"task_id": "A", "when": "today"},
        ),
        ("defer-task", {"uuid": "A"}, {"task_id": "A"}),
        ("modify-task", {"id": "A", "task_id": None}, {"task_id": "A"}),
        # An explicit task_id wins; the stray argument still fails validation.
        ("modify-task", {"id": "A", "task_id": "B"}, {"id": "A", "task_id": "B"}),
        # Tools with an `id` of their own, or without a task_id, are left alone.
        ("show-in-app", {"id": "today"}, {"id": "today"}),
        ("bulk-cancel", {"id": "A"}, {"id": "A"}),
    ],
)
async def test_id_and_uuid_are_accepted_as_task_id(tool, sent, seen):
    _, captured = await _call(ClientCompatibilityMiddleware(), tool, sent)
    assert captured["args"] == seen


async def test_a_call_with_id_reaches_the_handler():
    """Through the real server: past validation, to a check that writes nothing."""
    from things_mcp.fast_server import mcp

    args = {"id": "AAAAAAAAAA", "check_items": ["1"], "duplicate": True}
    async with Client(mcp) as client:
        result = await client.call_tool("modify-task", args, raise_on_error=False)
    assert "cannot be combined with duplicate" in result.content[0].text


async def test_task_id_tools_match_the_registered_tools():
    from things_mcp.fast_server import mcp

    with_task_id = {
        t.name
        for t in await mcp.list_tools()
        if "task_id" in t.parameters["properties"]
    }
    assert with_task_id == TASK_ID_TOOLS


@pytest.mark.parametrize(
    ("name", "warns"), [("modify-task", True), ("search-tasks", False)]
)
async def test_late_write_is_not_reported_as_not_done(name, warns):
    """The tools block, so a late answer comes from a call that did its work."""
    server = FastMCP("t", middleware=[ClientCompatibilityMiddleware()])

    @server.tool(name=name, timeout=0.01)
    async def late() -> str:
        time.sleep(0.05)
        return "done"

    async with Client(server) as client:
        result = await client.call_tool(name, {}, raise_on_error=False)
    text = result.content[0].text
    assert result.is_error and "timed out" in text
    assert ("may still have been made" in text) is warns
