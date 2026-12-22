"""The guest key end to end: real HTTP auth, a made-up Things database."""

import json
import types

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.utilities.tests import asgi_client
from pydantic import SecretStr

from tests.test_sqlite_reader_checklist import _insert_task, _things_date, test_db
from things_mcp import cache, guest, reader, sqlite_reader, write_overlay
from things_mcp.prompts import register_prompts
from things_mcp.resources import register_resources
from things_mcp.server_core import create_mcp_server
from things_mcp.settings import get_settings
from things_mcp.tools_batch import register_batch_tools
from things_mcp.tools_gtd_core import register_gtd_core_tools
from things_mcp.tools_gtd_organize import register_gtd_organize_tools
from things_mcp.tools_gtd_reflect import register_gtd_reflect_tools
from things_mcp.tools_utility import register_utility_tools

pytestmark = [pytest.mark.unit]
__all__ = ["test_db"]  # fixture, reused

OWNER_KEY = "tmcp_made-up-owner-key"
GUEST_KEY = "tmcp_made-up-guest-key"
GUEST_TOOLS = {"get-tasks", "search-tasks", "get-projects", "get-project"}
# "HIDDEN" marks every title, note and uuid the guest must never see.
VISIBLE = {"open-tagged", "open-in-project", "open-under-heading", "open-inbox"}


@pytest.fixture
def guest_env(monkeypatch, tmp_path):
    """Guest settings, no .env, fresh settings cache."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("THINGS_MCP_API_KEY", OWNER_KEY)
    monkeypatch.setenv("THINGS_MCP_GUEST_API_KEY", GUEST_KEY)
    monkeypatch.setenv("THINGS_MCP_GUEST_ORG", "acme")
    monkeypatch.setenv("THINGS_MCP_GUEST_TAG", "Shared")
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


@pytest.fixture(params=["sqlite", "things-py"])
def things_db(request, guest_env, test_db):
    """Made-up rows, read through either backend."""
    conn, db_path = test_db
    conn.executemany(
        "INSERT INTO TMArea (uuid, title) VALUES (?, ?)",
        [("area-HIDDEN", "Area HIDDEN"), ("area-tagged-HIDDEN", "Tagged HIDDEN")],
    )
    conn.executemany(
        "INSERT INTO TMTag (uuid, title) VALUES (?, ?)",
        [("t1", "shared"), ("t2", "tag HIDDEN"), ("t3", "shared-not HIDDEN")],
    )
    conn.execute("INSERT INTO TMAreaTag VALUES ('area-tagged-HIDDEN', 't1')")

    def add(uuid, *tags, title=None, **kwargs):
        _insert_task(conn, uuid, title or f"Title {uuid}", **kwargs)
        conn.executemany(
            "INSERT INTO TMTaskTag VALUES (?, ?)", [(uuid, t) for t in tags]
        )

    day = _things_date(2099, 1, 1)
    add("open-project", "t1", "t2", type=1, area="area-HIDDEN")
    add("project-HIDDEN", "t2", type=1, area="area-HIDDEN")
    # Same name as the visible project: must not surface as an ambiguity.
    add("twin-HIDDEN", type=1, title="Title open-project")
    add("head-open", type=2, project="open-project", title="Heading")
    add("head-HIDDEN", type=2, project="project-HIDDEN")

    add("open-tagged", "t1", "t2", project="project-HIDDEN", area="area-HIDDEN")
    add("open-in-project", "t2", project="open-project", deadline=day)
    add("open-under-heading", heading="head-open")
    add("open-inbox", "t1", start=0)
    add("done-in-project", project="open-project", status=3, stopDate=1700000000)
    add("trash-tagged", "t1", trashed=1)

    add("loose-HIDDEN", "t2", deadline=day, notes="note HIDDEN")
    add("similar-tag-HIDDEN", "t3")
    add("in-project-HIDDEN", project="project-HIDDEN")
    add("under-heading-HIDDEN", heading="head-HIDDEN")
    add("in-tagged-area-HIDDEN", area="area-tagged-HIDDEN")
    add("inbox-HIDDEN", start=0)
    add("done-HIDDEN", status=3, stopDate=1700000000)
    add("trash-HIDDEN", trashed=1)
    conn.commit()

    guest_env.setenv("THINGSDB", db_path)
    write_overlay.get_overlay().clear()
    write_overlay.record_write("just written HIDDEN", tags=["shared"])
    direct = sqlite_reader.ThingsSQLiteReader(db_path)
    assert direct.is_available
    guest_env.setattr(reader, "_reader", direct if request.param == "sqlite" else False)
    yield conn
    direct.close()
    write_overlay.get_overlay().clear()


@pytest.fixture
def server(things_db):
    mcp = create_mcp_server()
    register_gtd_core_tools(mcp)
    register_gtd_organize_tools(mcp)
    register_gtd_reflect_tools(mcp)
    register_utility_tools(mcp)
    register_batch_tools(mcp)
    register_resources(mcp)
    register_prompts(mcp)

    # Added later without the guest tag, by someone who never heard of guests.
    @mcp.tool
    def later_tool() -> str:
        return "HIDDEN"

    @mcp.resource("later://{name}")
    def later_template(name: str) -> str:
        return "HIDDEN"

    return mcp


def as_guest(server):
    return asgi_client(server, auth=GUEST_KEY)


def as_owner(server):
    return asgi_client(server, auth=OWNER_KEY)


def ids(result) -> set[str]:
    return {row["uuid"] for row in result.structured_content["data"]}


def dump(result) -> str:
    return json.dumps(result.structured_content) + result.content[0].text


async def test_guest_lists_only_the_four_read_tools(server):
    async with as_guest(server) as client:
        assert {t.name for t in await client.list_tools()} == GUEST_TOOLS
        assert await client.list_resources() == []
        assert await client.list_resource_templates() == []
        assert await client.list_prompts() == []


async def test_guest_cannot_use_anything_else_by_name(server):
    async with as_owner(server) as client:
        tools = [t.name for t in await client.list_tools()]
        resources = [str(r.uri) for r in await client.list_resources()]
        prompts = [p.name for p in await client.list_prompts()]
        assert len(tools) > 30 and resources and prompts
        assert len(await client.list_resource_templates()) == 1
    async with as_guest(server) as client:
        for name in set(tools) - GUEST_TOOLS:
            with pytest.raises(Exception, match="Authorization failed"):
                await client.call_tool(name, {})
        for uri in [*resources, "later://x"]:
            with pytest.raises(Exception, match="Authorization failed"):
                await client.read_resource(uri)
        for name in prompts:
            with pytest.raises(Exception, match="Authorization failed"):
                await client.get_prompt(name, {"outcome": "x"})


async def test_guest_sees_tagged_items_and_items_of_tagged_projects(server):
    async with as_guest(server) as client:
        tasks = await client.call_tool("get-tasks", {})
        assert ids(tasks) == VISIBLE
        assert tasks.structured_content["meta"]["total_count"] == len(VISIBLE)

        limited = await client.call_tool("get-tasks", {"limit": 1})
        assert limited.structured_content["meta"]["total_count"] == len(VISIBLE)

        projects = await client.call_tool("get-projects", {"include_items": True})
        assert ids(projects) == {"open-project"}
        assert projects.structured_content["summary"] == "1 project"
        (project,) = projects.structured_content["data"]
        inside = {"open-in-project", "open-under-heading"}
        assert {t["uuid"] for t in project["tasks"]} == inside

        one = await client.call_tool("get-project", {"name_or_uuid": "open-project"})
        assert one.structured_content["meta"] == {
            "active_count": 2,
            "completed_count": 1,
        }


async def test_nothing_hidden_in_any_answer(server):
    views = "inbox today tomorrow upcoming anytime someday logbook trash deadlines"
    every = ["incomplete", "completed", "canceled"]
    calls = [("get-tasks", {"view": v, "status": every}) for v in views.split()]
    calls += [
        ("get-tasks", {"status": every}),
        ("search-tasks", {"status": every}),
        ("search-tasks", {"query": "title", "status": every}),
        ("search-tasks", {"deadline": "2099-01-01"}),
        ("search-tasks", {"tag": "shared"}),
        ("get-projects", {"include_items": True, "status": every}),
        ("get-project", {"name_or_uuid": "open-project"}),
        ("get-project", {"name_or_uuid": "TITLE OPEN-PROJECT"}),
        ("get-project", {"name_or_uuid": "open-tagged"}),
    ]
    async with as_guest(server) as client:
        for tool, args in calls:
            assert "HIDDEN" not in dump(await client.call_tool(tool, args)), args
        trash = await client.call_tool("get-tasks", {"view": "trash"})
        assert ids(trash) == {"trash-tagged"}
        logbook = await client.call_tool("get-tasks", {"view": "logbook"})
        assert ids(logbook) == {"done-in-project"}

    # The same calls do contain hidden rows for the owner, so the check bites.
    async with as_owner(server) as client:
        assert "HIDDEN" in dump(await client.call_tool("get-tasks", {}))


async def test_names_of_hidden_containers_are_empty(server):
    async with as_guest(server) as client:
        rows = (await client.call_tool("get-tasks", {})).structured_content["data"]
        task = next(r for r in rows if r["uuid"] == "open-tagged")
        blank = ("project", "project_title", "area", "area_title")
        assert [task[k] for k in blank] == [None] * 4
        assert task["tags"] == ["shared"]
        inside = next(r for r in rows if r["uuid"] == "open-in-project")
        assert inside["project_title"] == "Title open-project"
        assert inside["tags"] == []


@pytest.mark.parametrize(
    ("tool", "arg", "hidden", "missing"),
    [
        ("search-tasks", "query", "HIDDEN", "no-such"),
        ("search-tasks", "query", "Area HIDDEN", "no-such"),
        ("search-tasks", "tag", "tag HIDDEN", "no-such"),
        ("search-tasks", "area", "Area HIDDEN", "no-such"),
        ("search-tasks", "area", "area-HIDDEN", "no-such"),
        ("search-tasks", "project", "Title project-HIDDEN", "no-such"),
        ("get-tasks", "project", "project-HIDDEN", "no-such"),
        ("get-tasks", "area", "Area HIDDEN", "no-such"),
        ("get-tasks", "context", "tag HIDDEN", "no-such"),
        ("get-project", "name_or_uuid", "project-HIDDEN", "no-such"),
        ("get-project", "name_or_uuid", "Title project-HIDDEN", "no-such"),
        ("get-project", "name_or_uuid", "loose-HIDDEN", "no-such"),
        ("get-project", "name_or_uuid", "area-HIDDEN", "no-such"),
        ("get-project", "name_or_uuid", "t2", "no-such"),
    ],
)
async def test_hidden_answers_like_missing(server, tool, arg, hidden, missing):
    async def ask(client, value):
        try:
            answer = dump(await client.call_tool(tool, {arg: value}))
        except ToolError as exc:
            answer = str(exc)
        return answer.replace(value, "<asked>")

    async with as_guest(server) as client:
        assert await ask(client, hidden) == await ask(client, missing)


async def test_owner_sees_everything(server):
    async with as_owner(server) as client:
        assert "later_tool" in {t.name for t in await client.list_tools()}
        assert "HIDDEN" in str(await client.read_resource("things://stalled-projects"))
        rows = (await client.call_tool("get-tasks", {})).structured_content["data"]
        assert {"loose-HIDDEN", "in-project-HIDDEN", *VISIBLE} <= {
            r["uuid"] for r in rows
        }
        task = next(r for r in rows if r["uuid"] == "open-tagged")
        assert task["project_title"] == "Title project-HIDDEN"
        assert task["tags"] == ["shared", "tag HIDDEN"]
        with pytest.raises(ToolError, match="Unknown tool"):
            await client.call_tool("no-such-tool", {})


async def test_callers_do_not_share_answers(server):
    """Owner, guest, owner: neither fills a cache the other reads."""
    async with as_owner(server) as owner, as_guest(server) as guest_client:
        before = ids(await owner.call_tool("get-tasks", {}))
        assert ids(await guest_client.call_tool("get-tasks", {})) == VISIBLE
        assert ids(await owner.call_tool("get-tasks", {})) >= before - {None}


def test_cached_reads_are_bypassed_for_a_guest(monkeypatch):
    calls = []

    @cache.cached(ttl=60)
    def made_up_guest_cache_read():
        calls.append(1)
        return [len(calls)]

    who = types.SimpleNamespace(guest=False)
    monkeypatch.setattr(cache, "is_guest", lambda: who.guest)
    assert made_up_guest_cache_read() == [1]
    who.guest = True
    assert made_up_guest_cache_read() == [2]
    who.guest = False
    assert made_up_guest_cache_read() == [1]


async def test_a_failing_tag_lookup_shows_nothing(server, monkeypatch):
    def broken(tag):
        raise RuntimeError("made up")

    monkeypatch.setattr(guest, "_visible_ids", broken)
    async with as_guest(server) as client:
        for tool in ("get-tasks", "get-projects"):
            with pytest.raises(ToolError):
                await client.call_tool(tool, {})


async def test_tokens(guest_env):
    auth = create_mcp_server().auth
    assert (await auth.verify_token(OWNER_KEY)).scopes == []
    assert (await auth.verify_token(GUEST_KEY)).scopes == ["acme"]
    assert await auth.verify_token("nope") is None
    assert await auth.verify_token("") is None


async def test_without_a_guest_key_nothing_changes(guest_env):
    guest_env.setenv("THINGS_MCP_GUEST_API_KEY", "")
    get_settings.cache_clear()
    server = create_mcp_server()
    assert await server.auth.verify_token(GUEST_KEY) is None
    assert await server.auth.verify_token("") is None
    assert not any(isinstance(m, guest.GuestMiddleware) for m in server.middleware)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("THINGS_MCP_GUEST_API_KEY", OWNER_KEY, "must differ"),
        ("THINGS_MCP_GUEST_API_KEY", f" {OWNER_KEY} ", "must differ"),
        ("THINGS_MCP_GUEST_ORG", "", "needs"),
        ("THINGS_MCP_GUEST_TAG", " ", "needs"),
    ],
)
def test_refuses_to_start(guest_env, name, value, message):
    guest_env.setenv(name, value)
    get_settings.cache_clear()
    with pytest.raises(ValueError, match=message) as error:
        create_mcp_server()
    assert OWNER_KEY not in str(error.value)
    assert GUEST_KEY not in repr(get_settings())
    assert isinstance(get_settings().things_mcp_guest_api_key, SecretStr)
