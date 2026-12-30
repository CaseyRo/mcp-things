
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Things MCP is a Model Context Protocol server for Things 3 (macOS task management app). It enables AI assistants to interact with Things 3 through natural language via the FastMCP framework. **macOS only** - requires native AppleScript and URL scheme access.

## Setup

**Prerequisites:** macOS, Things 3 installed with scripting permissions, Python 3.12+, uv package manager

```bash
# Clone and install
git clone https://github.com/CaseyRo/mcp-things.git
cd mcp-things
uv sync

# Configure authentication token
uv run python scripts/configure_token.py
```

## Common Commands

```bash
# Run server
uv run server                    # Production mode (binds to 127.0.0.1:8009)
uv run dev                       # Same entry point as `server` (no auto-reload)

# Lint and format
uv run ruff check .
uv run ruff format .

# Run tests
uv run pytest                                    # Default: excludes `real` tests; never touches the live app, database or state folder
uv run python -m pytest tests -m real            # Real integration tests only
uv run python -m pytest tests --cov=src/things_mcp --cov-report=term-missing  # With coverage
```

## Architecture

```
src/things_mcp/
├── fast_server.py           # Entry point: creates MCP server, registers all tools
├── server_core.py           # Server factory, client-aware middleware, schema transforms
├── client_compat.py         # Client compatibility: Accept header patches, transport middleware
├── tool_annotations.py      # Shared TOOL_ANNOTATIONS dict
├── tools_gtd_core.py        # GTD Engage/Capture/Clarify tools (6 tools)
├── tools_gtd_organize.py    # GTD Organize stage tools (10 tools)
├── tools_gtd_reflect.py     # GTD Reflect stage tools (2 tools)
├── tools_utility.py         # Utility tools: search, list, triage insights (8 tools)
├── tools_batch.py           # Batch tools: bulk-capture, bulk-complete, bulk-cancel, bulk-modify, bulk-triage (5 tools)
├── resolvers.py             # Name-to-UUID resolution (shared by tool modules)
├── triage_tracker.py        # Triage action tracking, categorization, trend analysis
├── dashboard.html           # GTD Health Dashboard (currently disabled)
├── auth.py                  # Bearer token auth (BearerTokenVerifier via FastMCP TokenVerifier)
├── guest.py                 # Guest key: which components and rows it may see (deny by default)
├── input_validation.py      # Input validation (tag names, show-in-app IDs, name/notes length, UUID format)
├── url_scheme.py            # Things URL scheme builders + execution (things:///)
├── applescript_bridge.py    # AppleScript execution (run_applescript())
├── formatters.py            # Output formatting for todos/projects/areas
├── utils.py                 # circuit_breaker, rate_limiter, app_state
├── logging_config.py        # Structured logging with redaction
├── tag_handler.py           # Auto-creates missing tags
└── config.py                # Configuration management
```

**Tool Organization by GTD Stage (31 tools total):**

- **Engage** (3): get-tasks, focus-mode, complete-task
- **Capture** (1): capture-task
- **Clarify** (2): process-inbox, convert-to-project
- **Organize** (10): schedule-task, delegate-task, defer-task, plan-project, modify-task, create-area, modify-project, modify-area, delete-area, merge-areas
- **Reflect** (2): daily-review, weekly-review
- **Utility** (8): search-tasks, get-projects, get-project, get-areas, get-area, get-tags, show-in-app, triage-insights
- **Batch** (5): bulk-capture, bulk-complete, bulk-cancel, bulk-modify, bulk-triage

**Data Flow:**

1. Read operations: FastMCP → things-py (SQLite) → format response
2. Write operations: FastMCP → URL scheme builder → macOS `open -g` → Things app

## Key Patterns

- **Tool registration**: Use `@mcp.tool(name="kebab-case", annotations=TOOL_ANNOTATIONS["name"], output_schema=output_schema_for(ToolEnvelope[<DataT>]))`. The `output_schema=` kwarg is **mandatory** for every tool — auto-derivation does not apply when the return type is `ToolResult`.
- **Async tools**: All tool functions must be `async def` and take a `ctx: Context` parameter
- **Return shape**: Every tool returns a `ToolResult` built via `make_result(...)`, `write_result(...)`, or `bulk_result(...)` from `tool_results.py`. The structured payload is a `ToolEnvelope[DataT]` with three fields — `data` (typed payload), `summary` (one-sentence headline), `meta` (free-form bag for warnings/truncation/cache info). The text block is always explicit; FastMCP's auto-derived text would emit raw JSON and regress text-only clients.
- **Error handling**: Raise `ToolError("message")` for failures. MCP's protocol-level `isError: true` is the source of truth — the envelope deliberately has no `ok` / `success` field.
- **Progress**: Batch tools report progress with `await ctx.report_progress(...)`; operational logging goes through `get_logger(__name__)`, not the MCP context
- **Tool timeouts**: Write tools use `timeout=WRITE_TIMEOUT` (50 s), read tools use `timeout=READ_TIMEOUT` (45 s), both from `tool_annotations.py`. Tools block while they work, so fastmcp cannot stop them early: it only throws the late answer away
- **Logging**: Use `get_logger(__name__)`, redact sensitive data (never log task titles/notes)
- **Tags**: Call `ensure_tags_exist(tags)` before using tags in write operations
- **Guest key** (`guest.py`): the owner's token has no scopes, a guest's carries `THINGS_MCP_GUEST_ORG`. A guest reaches only components tagged `guest` (`TOOL_TAGS`), so a new one stays closed. Before you tag a tool `guest`, make sure every row it reads comes through `reader.py`, or wrap a direct `things.*` call in `guest.visible()` / `visible_item()`; filter before counting or paging.
- **Batch tools**: Use `bulk-*` prefix for N-item versions of singular tools. Use Pydantic models for typed input schemas (e.g., `CaptureItem`, `TriageDecision`). Validate UUIDs with `validate_uuid_list()` from `input_validation.py`. Return `BulkResult` via `bulk_result(...)` with per-item `succeeded_ids` / `failed_ids` / `errors`.

### Domain models (`models.py`)

The structured envelope is generic over a `DataT` payload chosen per tool: `Todo`, `Project`, `Area`, `Tag`, `WriteResult`, `BulkResult`, `FocusResult`, `ReviewReport`, `TriageInsights`, `ShowInAppResult`, or a `list[…]` of these. List-view read tools (`get-tasks`, `search-tasks`) leave `Todo.checklist` empty for performance; detail-view tools (`get-project`, `focus-mode`, single-mode `process-inbox`) populate it via `db.checklist_items()`.

## Environment Variables

```bash
THINGS_MCP_HOST=127.0.0.1    # Server bind address (default: localhost)
THINGS_MCP_PORT=8009         # Server port
THINGS_MCP_TRANSPORT=streamable-http  # Transport: "streamable-http" (default, SSE removed)
THINGS_AUTH_TOKEN=your-token     # REQUIRED: Get from Things → Settings → General → Enable Things URLs
THINGS_MCP_API_KEY=tmcp_xxx      # Server API key for bearer-token clients (auto-generated on first run)
THINGS_MCP_GUEST_API_KEY=        # Optional second key for a guest organisation (unset = no guest)
THINGS_MCP_GUEST_ORG=            # The guest token's scope; required with a guest key
THINGS_MCP_GUEST_TAG=            # Things tag that opens an item to the guest; required with a guest key
THINGS_MCP_DEBUG=false           # Enable verbose debug logging to console (default: INFO only)
THINGS_MCP_DISABLE_BACKGROUND_OSASCRIPT=1  # Debug: show Things in foreground
THINGS_MCP_PUBLIC_URL=           # Public HTTPS URL used as the auth base_url (default: http://host:port)
RETRY_ATTEMPTS=3                 # Retries for failed operations (1-10)
RETRY_DELAY=1.0                  # Seconds between retries (0.1-30)
THINGSDB=                        # Override path to the Things SQLite database (read layer)
```

**Important:** The `THINGS_AUTH_TOKEN` is required for all write operations (create, update, delete, modify, merge). This includes the CRUD tools: `modify-project`, `modify-area`, `delete-area`, `merge-areas`, and enhanced `create-area`/`plan-project`. Without it, write operations will fail silently. Configure via `.env` file or environment variable.

**Important:** The `THINGS_MCP_API_KEY` is required for all MCP client connections (both read and write tools). If not set, one is auto-generated on first startup (format: `tmcp_<urlsafe-base64-32>`) and saved to `.env`. All clients must send `Authorization: Bearer <key>` header. Uses FastMCP's `TokenVerifier` with `hmac.compare_digest` for timing-safe comparison.

## OpenSpec Workflow

This project uses OpenSpec for spec-driven development. When planning features or breaking changes:

1. Review `openspec/project.md` for conventions
2. Run `openspec list` to see active changes
3. Run `openspec list --specs` to see existing capabilities
4. Create proposals in `openspec/changes/<change-id>/` with:
   - `proposal.md` - Why and what changes
   - `tasks.md` - Implementation checklist
   - `design.md` - Technical decisions (if needed)
   - `specs/<capability>/spec.md` - Requirement deltas
5. Validate with `openspec validate <change-id> --strict`

Drive the lifecycle with the user-scope OpenSpec skills: `/openspec-propose` (new change), `/openspec-apply-change` (implement it), `/openspec-archive-change` (archive it).

## Testing Notes

- Default run is isolated: `pytest tests` excludes `real` (addopts in pytest.ini), and `tests/conftest.py` moves HOME to a temp folder, ignores `.env`, and fails a test that starts `osascript` or `open`. Never import `things_mcp` at the top of `conftest.py`; its paths are fixed at import
- HTTP tests use `mcp_client` (one server process per session) or `running_server(...)` for their own; a server that does not answer fails the test with its output, it never skips
- `-m real` must start the marker expression; such a run uses the live app and runs only `real` tests
- Markers: `unit`, `integration`, `real`, `slow`; real tests require Things 3 (local/deployment only, never in CI)
- Real tests need Things 3 running + `THINGS_AUTH_TOKEN` in `.env`; test data uses `MCP-TEST-` prefix and auto-cleans
- Results saved to `test-results/test-results.md` (plugin in conftest)
- Main branch is `source` (not `main`)

## Client Compatibility & Endpoints

The server uses streamable-http transport (SSE transport removed as deprecated):

| Endpoint | Transport | Clients | Use Case |
|----------|-----------|---------|----------|
| `/mcp` | Streamable-HTTP | Claude Desktop, n8n, ChatGPT | All MCP clients (bearer token required) |
| `/dashboard` | HTTP | Browser | GTD Health Dashboard — **currently disabled** |
| `/dashboard/data` | HTTP/JSON | Browser JS | Dashboard data API — **currently disabled** |

**Transport Configuration:**

```bash
THINGS_MCP_TRANSPORT=streamable-http  # Default: streamable-http transport (only option)
```

**Client Setup:**

- **Claude Code / n8n / ChatGPT**: Use `http://localhost:8009/mcp` with `Authorization: Bearer <api-key>` header. API key is in `.env` as `THINGS_MCP_API_KEY` (auto-generated on first run if not set).

## Client Compatibility Middleware

`ClientCompatibilityMiddleware` in `server_core.py` handles all client-specific quirks using FastMCP middleware hooks:

**`on_list_tools` — Client-aware schema transforms:**

- Detects client type via `User-Agent` header (ChatGPT, n8n, Claude, unknown)
- Transforms are applied to **both** `inputSchema` (`tool.parameters`) and `outputSchema` (`tool.output_schema`) so structured tool responses pass strict-mode validators end-to-end.
- **All clients**: Flattens `anyOf` → type arrays (valid JSON Schema, needed for n8n). The flattener recurses into `properties`, `items`, `additionalProperties`, and `$defs` so nested envelope payloads (e.g. `Project` with embedded `Todo` items) are fully unwrapped.
- **ChatGPT only**: Applies strict-mode transforms (`additionalProperties: false`, all fields required with nullable types)
- Non-ChatGPT clients get standard schemas where optional params are truly optional, saving LLM tokens

**`on_call_tool` — Request sanitization:**

- Strips n8n-specific extra parameters (`toolCallId`, `sessionId`, `action`, `chatInput`) per [n8n bug #21500](https://github.com/n8n-io/n8n/issues/21500)
- Strips null values for optional fields (n8n sends explicit nulls)
- Renames `id` / `uuid` to `task_id` for the tools in `TASK_ID_TOOLS` (a test keeps that set equal to the registered tools)
- Tracks tool call statistics for shutdown summary

## Important Constraints

- **macOS required**: No Docker support due to AppleScript/URL scheme dependencies
- **Python 3.12+**: Uses modern type hints and f-strings
- **Log redaction**: Never log task titles, notes, or user content
- **AppleScript has a time limit**: `run_applescript` returns `False` when the script failed and raises `AppleScriptTimeout` when it was cut off. Either way a loop may be half done, so read back before you report a failure (`_set_status` in `tools_batch.py`)
- **Things URL scheme**: Write operations have no direct response. Create tools read the new to-do back by exact title + creation time (`reader.read_back`, CDI-1588) to return its real `thing_id`; null means "not yet confirmed", not failure

## fastmcp 4 idioms

- `fastmcp>=4.0.10,<5.0.0`; streamable-http with `stateless_http=True` passed to `run()`/`http_app()`, never the constructor (v4 rejects it).
- Annotations are snake_case (`read_only_hint`, `destructive_hint`, ...). CI runs with `FASTMCP_MCP_CAMELCASE_COMPAT=false`, so camelCase access fails the build.
- Failures raise `ToolError`. A returned error payload is logged by usage telemetry as `outcome: ok`.
- `src/things_mcp/usage.py` is vendored verbatim from `CDiT-infrastructure/scripts/mcp_usage_middleware.py`; re-copy it, never edit it here.
- Releases are tag-only: the release workflow pushes the next `v*` tag and commits nothing to the protected branch. Never bump `version` in `pyproject.toml`. No PyPI publishing (dropped 2026-06).
- Testing: the `mcp-testing` skill. Release/deploy: the `cdit-release-pipeline` skill. Fleet conventions: `CDiT-infrastructure/docs/wiki/topics/mcp-fleet.md`.
- launchd runs the live server from this checkout's `.venv/bin/python` (`de.cdit.mcp-things`, port 8009). Work in a `git worktree` with its own venv; never touch the live checkout's venv, never restart the launchd job, and never `pkill -f` (it killed the live apple-notes server on 2026-09-28). Run test servers on another port and stop them by PID.
- Interpreter: the Things/Notes Automation TCC grants are keyed to uv's `cpython-3.12.11`; don't let `uv` re-resolve the live venv onto another Python.

## Decisions and gotchas

- **Tools are GTD verbs per phase, not CRUD endpoints (Casey, 23 Nov 2026, after COS-277).** The GTD framing (capture, clarify, organize, reflect, engage) is the point of this server; a REST surface is what every other Things MCP already is. When you propose a new tool or parameter, say which GTD phase it serves. Known drift: `modify-task` keeps absorbing parameters, the `bulk-*` tools are named by mechanics, the area tools are plain CRUD. Decided, do not re-raise: on COS-277 `complete-task` was folded into `bulk-complete`, and Casey chose to keep that as shipped; the `complete-task` alias goes in the next release.
- **Clearing a deadline or `when` takes a sentinel (CDI-1167, fixed 30 May 2026).** Pass `none`, `clear`, `remove` or `null` (any case). An empty string also clears, but `ClientCompatibilityMiddleware.on_call_tool` strips empty and null optional params for some clients, so the sentinel is the documented path. One call can do both: `modify-task(when="someday", deadline="none")` defers to Someday and drops the deadline. `_normalize_clearable_date()` in `tools_gtd_organize.py` maps the sentinels to `""`, which the URL layer sends as `deadline=` and Things reads as a clear.
- **A project id through the to-do `update` URL is a silent no-op (CDI-1880, fixed 28 Sep 2026).** Until then `modify-task` on a project said "Task updated." and changed nothing, and `modify-project` sent `deadline="none"` as a literal string. On 13 Sep 2026 this looked like a stale process or a Things limitation; the audit on 27 Sep 2026 found the item was a project. `modify-task` now routes a project id to `modify-project`, and `modify-project` normalizes the sentinels too. Still verify a deadline clear by reading the item back, and check the item's type before trusting an "updated" message.
- **Before calling something an upstream Things limitation, read the handler and the middleware (27 Sep 2026).** The deadline clear was first framed as something Things cannot do. It was not: the handler treated empty as "no change" and the compat middleware dropped the param.
