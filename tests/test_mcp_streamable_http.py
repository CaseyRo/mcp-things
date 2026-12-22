"""Integration tests for the streamable-http transport.

Each test sends real HTTP requests to a server process (`mcp_client`) and checks
what a client gets back, n8n's and ChatGPT's special treatment included.
"""

import json
import time

import pytest

from tests.conftest import generate_test_title

CHATGPT = "ChatGPT-User/1.0"
N8N = "n8n"


async def list_tools_as(mcp_client, user_agent):
    """The tools by name, as a client with this User-Agent gets them."""
    mcp_client.client.headers["User-Agent"] = user_agent
    response = await mcp_client.list_tools()
    return {tool["name"]: tool for tool in response["result"]["tools"]}


def object_schemas(schema):
    """Every object schema with properties in `schema`, itself and nested ones."""
    if "properties" in schema:
        yield schema
    for value in schema.values():
        if isinstance(value, dict):
            yield from object_schemas(value)


@pytest.mark.integration
class TestStreamableHTTPTransport:
    """Test streamable-http transport compliance and client compatibility."""

    @pytest.mark.asyncio
    async def test_tool_discovery(self, mcp_client):
        """Every listed tool has the fields a client needs, by their wire names."""
        response = await mcp_client.list_tools()

        tools = response["result"]["tools"]
        assert tools
        for tool in tools:
            assert tool["name"]
            assert tool["description"]
            assert tool["inputSchema"]["type"] == "object"
            assert {"data", "summary", "meta"} <= set(
                tool["outputSchema"]["properties"]
            )

    @pytest.mark.asyncio
    async def test_tool_invocation(self, mcp_client):
        """A tool call returns both the text and the structured result."""
        response = await mcp_client.call_tool("get-cache-stats")

        result = response["result"]
        assert result["content"][0]["type"] == "text"
        assert "Cache Statistics" in result["content"][0]["text"]
        assert "hit_rate" in result["structuredContent"]["data"]

    @pytest.mark.asyncio
    async def test_tool_invocation_optional_params(self, mcp_client):
        """An optional argument reaches the tool."""
        response = await mcp_client.call_tool("triage-insights", {"days": 3})

        assert response["result"]["structuredContent"]["data"]["period_days"] == 3

    @pytest.mark.asyncio
    async def test_tool_invocation_invalid_tool_name(self, mcp_client):
        """An unknown tool gives an error that names it."""
        with pytest.raises(ValueError, match="Unknown tool: 'invalid-tool-name'"):
            await mcp_client.call_tool("invalid-tool-name")

    @pytest.mark.asyncio
    async def test_tool_invocation_invalid_parameters(self, mcp_client):
        """A value of the wrong type gives an error that names the parameter."""
        with pytest.raises(ValueError, match=r"(?s)days.*valid integer"):
            await mcp_client.call_tool("triage-insights", {"days": "many"})

    @pytest.mark.asyncio
    async def test_n8n_extra_params_stripped(self, mcp_client):
        """n8n's own fields are dropped; any other unknown argument is refused."""
        response = await mcp_client.call_tool_with_n8n_params(
            "triage-insights", {"days": 3}
        )
        assert response["result"]["structuredContent"]["data"]["period_days"] == 3

        with pytest.raises(ValueError, match=r"(?s)notFromN8n.*Unexpected keyword"):
            await mcp_client.call_tool("triage-insights", {"notFromN8n": "x"})

    @pytest.mark.asyncio
    async def test_n8n_null_values_handled(self, mcp_client):
        """An explicit null counts as not given: `days` is an int, 7 by default."""
        response = await mcp_client.call_tool("triage-insights", {"days": None})

        assert response["result"]["structuredContent"]["data"]["period_days"] == 7

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_agent", [N8N, CHATGPT, "claude-user"])
    async def test_anyof_schema_flattening(self, mcp_client, user_agent):
        """Every client gets type arrays instead of anyOf."""
        tools = await list_tools_as(mcp_client, user_agent)

        for tool in tools.values():
            schemas = json.dumps([tool["inputSchema"], tool["outputSchema"]])
            assert '"anyOf"' not in schemas, tool["name"]
        energy = tools["get-tasks"]["inputSchema"]["properties"]["energy"]
        assert energy["type"] == ["string", "null"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_agent", [CHATGPT, "openai-mcp/1.0.0"])
    async def test_chatgpt_gets_strict_schemas(self, mcp_client, user_agent):
        """ChatGPT: no additional properties, every field required, nested too."""
        tools = await list_tools_as(mcp_client, user_agent)

        for tool in tools.values():
            for schema in (tool["inputSchema"], tool["outputSchema"]):
                for model in object_schemas(schema):
                    assert model["additionalProperties"] is False, tool["name"]
                    assert set(model.get("required", [])) == set(model["properties"]), (
                        tool["name"]
                    )
        days = tools["triage-insights"]["inputSchema"]["properties"]["days"]
        assert days["type"] == ["integer", "null"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_agent", [N8N, "claude-user", "some-client/1.0"])
    async def test_other_clients_keep_optional_fields(self, mcp_client, user_agent):
        """Other clients get no strict schemas, also right after ChatGPT got its own."""
        await list_tools_as(mcp_client, CHATGPT)
        tools = await list_tools_as(mcp_client, user_agent)

        assert tools["capture-task"]["inputSchema"]["required"] == ["title"]
        insights = tools["triage-insights"]
        assert not insights["inputSchema"].get("required")
        assert insights["inputSchema"]["properties"]["days"]["type"] == "integer"
        assert "additionalProperties" not in insights["outputSchema"]

    @pytest.mark.real
    @pytest.mark.asyncio
    async def test_crud_create_todo(self, mcp_client, test_data_tracker):
        """Test CRUD: create todo via streamable-http."""
        title = generate_test_title("MCP-TEST-TODO")

        response = await mcp_client.call_tool(
            "add-todo",
            arguments={
                "title": title,
                "notes": "Test notes",
                "when": "today",
            },
        )

        assert "result" in response
        assert "content" in response["result"]
        content_text = response["result"]["content"][0].get("text", "")
        assert "Successfully created todo" in content_text or title in content_text

        # Give Things time to process
        time.sleep(1)

        # Track for cleanup - find the todo
        import things

        todos = things.search(title)
        if todos:
            test_data_tracker.add_todo(todos[0]["uuid"])

    @pytest.mark.real
    @pytest.mark.asyncio
    async def test_crud_read_todos(self, mcp_client):
        """Test CRUD: read todos via streamable-http."""
        response = await mcp_client.call_tool("get-tasks", arguments={})

        assert "result" in response
        assert "content" in response["result"]
        assert isinstance(response["result"]["content"], list)

    @pytest.mark.real
    @pytest.mark.asyncio
    async def test_crud_update_todo(self, mcp_client, test_data_tracker):
        """Test CRUD: update todo via streamable-http."""
        import things

        # Create a todo first
        title = generate_test_title("MCP-TEST-TODO")
        await mcp_client.call_tool(
            "add-todo",
            arguments={"title": title, "when": "today"},
        )
        time.sleep(1)

        # Find the todo
        todos = things.search(title)
        assert len(todos) > 0
        todo_id = todos[0]["uuid"]
        test_data_tracker.add_todo(todo_id)

        # Update the todo
        new_title = generate_test_title("MCP-TEST-TODO-UPDATED")
        response = await mcp_client.call_tool(
            "update-todo",
            arguments={"id": todo_id, "title": new_title, "notes": "Updated via MCP"},
        )

        assert "result" in response
        content_text = response["result"]["content"][0].get("text", "")
        assert "Successfully updated todo" in content_text

    @pytest.mark.real
    @pytest.mark.asyncio
    async def test_crud_delete_todo(self, mcp_client, test_data_tracker):
        """Test CRUD: delete/cancel todo via streamable-http."""
        import things

        # Create a todo first
        title = generate_test_title("MCP-TEST-TODO")
        await mcp_client.call_tool(
            "add-todo",
            arguments={"title": title, "when": "today"},
        )
        time.sleep(1)

        # Find the todo
        todos = things.search(title)
        assert len(todos) > 0
        todo_id = todos[0]["uuid"]
        test_data_tracker.add_todo(todo_id)

        # Cancel the todo
        response = await mcp_client.call_tool(
            "update-todo",
            arguments={"id": todo_id, "canceled": True},
        )

        assert "result" in response
        content_text = response["result"]["content"][0].get("text", "")
        assert "Successfully updated todo" in content_text

        # Verify cancellation
        time.sleep(1)
        todo = things.get(todo_id)
        assert todo.get("status") == "canceled"
