"""What the optional guest key may reach (deny by default).

Components: only tools, resources and prompts tagged ``guest``. Rows: only to-dos
and projects that carry ``THINGS_MCP_GUEST_TAG`` or sit in a project that does.
The guest's token carries a scope (the organisation); the owner's has none.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from fastmcp.server.auth import AuthContext
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import AuthMiddleware
from things.database import Database, list_factory

from .settings import get_settings

COMPONENT_TAG = "guest"

# Areas and headings are never open to a guest; `items` holds unfiltered children.
_BLANKED = {"area", "area_title", "heading", "heading_title", "items"}


def is_guest() -> bool:
    """True when the current request came in on the guest key."""
    token = get_access_token()
    return token is not None and bool(token.scopes)


def _component_allowed(ctx: AuthContext) -> bool:
    return not is_guest() or COMPONENT_TAG in ctx.component.tags


class GuestMiddleware(AuthMiddleware):
    """Hide and refuse every untagged tool, resource and prompt for a guest."""

    def __init__(self) -> None:
        super().__init__(auth=_component_allowed)

    async def __call__(self, context, call_next):
        # The owner skips it: AuthMiddleware also rewords "unknown tool" errors.
        if not is_guest():
            return await call_next(context)
        return await super().__call__(context, call_next)


def _visible_ids(tag: str) -> set[str]:
    """UUIDs of all to-dos and projects open to ``tag`` (already casefolded)."""
    db = Database()
    tag_ids = [t["uuid"] for t in db.get_tags() if t["title"].casefold() == tag]
    sql = f"""
        WITH tagged AS (
            SELECT tasks FROM TMTaskTag WHERE tags IN ({",".join("?" * len(tag_ids))})
        )
        SELECT uuid FROM TMTask
        WHERE type != 2  -- headings
            AND (
                uuid IN tagged
                OR project IN tagged
                OR heading IN (SELECT uuid FROM TMTask WHERE project IN tagged)
            )
    """
    return set(db.execute_query(sql, tag_ids, row_factory=list_factory))


def visible(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows this caller may see, hidden names blanked. Owner: unchanged."""
    if not is_guest():
        return rows
    tag = get_settings().things_mcp_guest_tag.strip().casefold()
    ids = _visible_ids(tag)
    result = []
    for row in rows or []:
        if row.get("uuid") not in ids:
            continue
        shown = {k: v for k, v in row.items() if k not in _BLANKED}
        if shown.get("project") not in ids:
            shown.pop("project", None)
            shown.pop("project_title", None)
        if shown.get("tags"):
            shown["tags"] = [t for t in shown["tags"] if t.casefold() == tag]
        result.append(shown)
    return result


def visible_item(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """One row, or None when it is missing or hidden (the caller can't tell which)."""
    if not row or not is_guest():
        return row
    return next(iter(visible([row])), None)


def guest_filtered(fn: Callable[..., list]) -> Callable[..., list]:
    """Pass a row-returning read through :func:`visible`."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        return visible(fn(*args, **kwargs))

    return wrapper
