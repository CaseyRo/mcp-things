"""Batch Tools: bulk operations that collapse N round-trips into 1 MCP call.

The `bulk-*` prefix denotes the N-item version of a singular tool:
- bulk-capture = N x capture-task (uses Things JSON URL scheme, 1 URL open)
- bulk-complete = N x complete-task (single AppleScript with UUID loop)
- bulk-cancel = N x modify-task(canceled=True) (single AppleScript with UUID loop)
- bulk-modify = N x modify-task (one JSON update list, 1 URL open, then a read-back)
- bulk-triage = N x (complete|cancel|defer|schedule|delegate|assign) grouped by action
"""

import asyncio
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import date
from functools import cache, partial
from typing import Annotated, Any, Literal

import things
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from . import reader as db
from .applescript_bridge import AppleScriptTimeout, run_applescript
from .formatters import to_dict_todo
from .input_validation import (
    validate_notes_length,
    validate_tag_names,
    validate_uuid_list,
)
from .logging_config import get_logger
from .models import BulkItemError, BulkResult, ToolEnvelope, output_schema_for
from .resolvers import resolve_list_id
from .tag_handler import ensure_tags_exist
from .tool_annotations import TOOL_ANNOTATIONS, WRITE_TIMEOUT, tags_for
from .tool_results import _iso, bulk_result, readback, unapplied
from .tools_gtd_organize import _normalize_clearable_date
from .triage_tracker import triage_tracker
from .url_scheme import (
    build_todo_object,
    build_update,
    execute_json,
    execute_url,
    launch_things,
    update_todo,
)
from .utils import app_state
from .write_overlay import record_write

logger = get_logger(__name__)


# --- Pydantic Models for typed LLM schemas ---


class CaptureItem(BaseModel):
    """A single item for bulk capture."""

    title: str = Field(..., description="What needs to be done")
    notes: str | None = Field(None, description="Additional details")
    when: Literal["today", "tomorrow", "evening", "anytime", "someday"] | None = Field(
        None, description="Schedule override (takes precedence over default_when)"
    )
    tags: list[str] | None = Field(
        None, description="Context tags like @computer, @phone"
    )
    deadline: str | None = Field(None, description="Deadline in YYYY-MM-DD format")
    checklist: list[str] | None = Field(
        None, description="Checklist items (native, tickable sub-rows), in order"
    )


class TriageDecision(BaseModel):
    """A single triage decision for an inbox item.

    Required fields per action:
    - complete/cancel: no additional fields
    - defer/schedule: `when` is required
    - delegate: `delegated_to` is required
    - assign: `project` is required (routes to convert-to-project)
    """

    task_id: str = Field(..., description="UUID of the task")
    action: Literal["complete", "cancel", "defer", "schedule", "delegate", "assign"] = (
        Field(..., description="What to do with this task")
    )
    when: str | None = Field(
        None,
        description="Required for defer/schedule (e.g. 'tomorrow', 'next-week', 'someday', YYYY-MM-DD)",
    )
    delegated_to: str | None = Field(
        None, description="Required for delegate — who to hand this to"
    )
    project: str | None = Field(
        None, description="Required for assign — project name or UUID"
    )
    notes: str | None = Field(None, description="Optional notes to append")

    @model_validator(mode="after")
    def check_required_fields(self):
        if self.action in ("defer", "schedule") and not self.when:
            raise ValueError(f"'when' is required for action='{self.action}'")
        if self.action == "delegate" and not self.delegated_to:
            raise ValueError("'delegated_to' is required for action='delegate'")
        if self.action == "assign" and not self.project:
            raise ValueError("'project' is required for action='assign'")
        return self


class TaskChange(BaseModel):
    """What to change on one task; fields left out stay as they are."""

    # A field this tool does not know must fail, not be dropped silently.
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(
        ...,
        # Callers often use the names it has in the results
        validation_alias=AliasChoices("task_id", "id", "uuid"),
        description="UUID of the task",
    )
    add_notes: str | None = Field(
        None, description="Text to append to the notes (Markdown)"
    )
    when: str | None = Field(
        None,
        description=(
            "today, tomorrow, evening, anytime, someday, or YYYY-MM-DD; "
            "add @HH:MM for a reminder"
        ),
    )
    deadline: date | None = Field(None, description="Deadline in YYYY-MM-DD format")
    add_tags: list[str] | None = Field(None, description="Tags to add")
    project: str | None = Field(
        None, description="Move to this project (name or UUID); not with area"
    )
    area: str | None = Field(
        None, description="Move to this area (name or UUID); not with project"
    )


def _error_result(message: str):
    """Raise a ToolError for standardized MCP error handling."""
    raise ToolError(message)


def _ensure_things_running():
    """Ensure Things app is running, raise ToolError if not."""
    if not app_state.update_app_state():
        if not launch_things():
            _error_result("Unable to launch Things app")


def _prefetch_titles(task_ids: list[str]) -> dict:
    """Pre-fetch task titles for result messages. Returns {uuid: title}."""
    titles = {}
    for tid in task_ids:
        try:
            task = things.get(tid)
            if task:
                titles[tid] = task.get("title", tid)
            else:
                titles[tid] = tid
        except Exception:
            titles[tid] = tid
    return titles


async def _read_changes(
    checks: dict[str, Callable[[dict[str, Any]], list[str]]],
) -> dict[str, list[str]]:
    """Read to-dos back after a write until every check comes back empty.

    ``checks`` maps a uuid to a function that lists what its row does not show.
    Returns the uuids that still miss something when the window closes, with that
    list. Things commits late (CDI-1255), so that means "not seen", not "failed".
    """
    missing: dict[str, list[str]] = {}
    for delay in db.READBACK_DELAYS:
        await asyncio.sleep(delay)
        missing = {}
        for uuid, check in checks.items():
            row = {}
            with suppress(Exception):  # an unreadable row shows nothing
                row = things.get(uuid) or {}
            if misses := check(row):
                missing[uuid] = misses
        if not missing:
            break
        checks = {uuid: checks[uuid] for uuid in missing}
    return missing


_STATUS = {"complete": "completed", "cancel": "canceled"}


async def _set_status(
    task_ids: list[str], action: Literal["complete", "cancel"]
) -> tuple[list[str], list[BulkItemError]]:
    """Complete or cancel tasks in one AppleScript: (ids done, errors for the rest).

    The script stops at its first error and is cut off at the time limit, so after
    a failure the database says which tasks were done.
    """
    status = _STATUS[action]
    uuid_list = ", ".join(f'"{tid}"' for tid in task_ids)
    script = (
        f'tell application "Things3"\n'
        f"  repeat with tid in {{{uuid_list}}}\n"
        f"    set status of (to do id tid) to {status}\n"
        f"  end repeat\n"
        f"end tell"
    )
    with suppress(AppleScriptTimeout):
        if run_applescript(script) is not False:
            return task_ids, []

    missing = await _read_changes(
        dict.fromkeys(
            task_ids, lambda row: [] if row.get("status") == status else [status]
        )
    )
    return [tid for tid in task_ids if tid not in missing], [
        BulkItemError(
            task_id=tid,
            action=action,
            reason=f"AppleScript failed and Things does not show it as {status}",
        )
        for tid in missing
    ]


def _status_result(
    action: str,
    done: list[str],
    errors: list[BulkItemError],
    titles: dict[str, str],
    retry: str = "Retrying is safe.",
    notes_missing: list[str] | None = None,
) -> ToolResult:
    """The bulk-complete / bulk-cancel answer, from what `_set_status` returned."""
    status = _STATUS[action]
    if not done:
        _error_result(
            f"AppleScript failed. Read back: Things shows none of the {len(errors)} "
            f"tasks as {status}. {retry}"
        )
    summary = f"{status.capitalize()} {len(done)} tasks"
    text = f"{summary}:\n" + "\n".join(f"- {titles.get(tid, tid)}" for tid in done)
    if errors:
        summary += f", {len(errors)} not {status}"
        text += f"\n\nNot {status}: {errors[0].reason}. {retry}\n" + "\n".join(
            f"- {titles.get(e.task_id, e.task_id)} ({e.task_id})" for e in errors
        )
    if notes_missing:
        summary += f"; notes not confirmed yet on {len(notes_missing)}"
        text += (
            "\n\nNotes sent, but Things does not show them yet. Look before you "
            "add them again:\n"
        ) + "\n".join(f"- {titles.get(tid, tid)} ({tid})" for tid in notes_missing)
    return bulk_result(
        requested=len(done) + len(errors),
        succeeded_ids=done,
        failed_ids=[e.task_id for e in errors],
        errors=errors,
        summary=f"{summary}.",
        text=text,
        by_action={action: len(done)},
        meta={"notes_unconfirmed": notes_missing} if notes_missing else None,
    )


def _check_change(change: TaskChange) -> None:
    """Refuse a change that cannot do what it says, before anything is sent."""
    if change.project and change.area:
        _error_result(
            "Provide project OR area, not both — they are mutually exclusive."
        )
    if change.when is not None and _normalize_clearable_date(change.when) == "":
        # The Things docs describe clearing for the update URL, not for JSON.
        _error_result("bulk-modify cannot clear a date; use modify-task(when='none').")
    if not _describe(change):
        _error_result(
            "Provide at least one modification "
            "(when, add_tags, project or area; in changes also add_notes or deadline)."
        )
    validate_notes_length(change.add_notes)
    validate_tag_names(change.add_tags)


def _describe(change: TaskChange) -> list[str]:
    """What a change does, in words."""
    parts = []
    if change.add_notes:
        parts.append("note added")
    if change.when:
        parts.append(f"scheduled to {change.when}")
    if change.deadline:
        parts.append(f"deadline {change.deadline}")
    if change.add_tags:
        parts.append(f"tagged with {', '.join(change.add_tags)}")
    if change.project:
        parts.append(f"moved to project {change.project}")
    if change.area:
        parts.append(f"moved to area {change.area}")
    return parts


# `when` values that unapplied() can compare; "next monday" is not one of them
_WHEN_WORDS = {"today", "tomorrow", "evening", "anytime", "someday"}


def _not_shown(
    change: TaskChange,
    list_id: str | None,
    before: dict[str, Any],
    row: dict[str, Any],
) -> list[str]:
    """The parts of a change that the row read back does not show."""
    if not row:
        return ["the task cannot be read back"]
    if row.get("heading") and not row.get("project"):
        # A to-do under a heading has its project on the heading
        heading = things.get(row["heading"]) or {}
        row = {**row, "project": heading.get("project")}
    misses = unapplied(
        to_dict_todo(row),
        list_id=list_id,
        list_type="area" if change.area else "project",
        tags=change.add_tags,
        when=change.when,
        deadline=change.deadline and change.deadline.isoformat(),
    )

    def count(notes: str | None) -> int:
        # Whitespace may come back different; the text itself does not
        return " ".join((notes or "").split()).count(" ".join(change.add_notes.split()))

    if change.add_notes and count(row.get("notes")) <= count(before.get("notes")):
        misses.append("add_notes (not in the notes yet)")
    day = (change.when or "").partition("@")[0].strip().lower()
    free_form = day and day not in _WHEN_WORDS and not _iso(day)
    if free_form and row.get("modified") == before.get("modified"):
        misses.append("when (nothing changed yet)")
    return misses


def register_batch_tools(mcp: FastMCP):
    """Register batch tools with the MCP server."""

    @mcp.tool(
        name="bulk-capture",
        annotations=TOOL_ANNOTATIONS["bulk-capture"],
        tags=tags_for("bulk-capture"),
        timeout=WRITE_TIMEOUT,
        output_schema=output_schema_for(ToolEnvelope[BulkResult]),
    )
    async def bulk_capture(
        items: list[CaptureItem] = Field(..., min_length=1, max_length=50),
        default_when: Literal["today", "tomorrow", "evening", "anytime", "someday"]
        | None = None,
        ctx: Context = None,
    ) -> ToolResult:
        """[tasks-gtd] Create multiple inbox items in one call. Batch version of capture-task.

        GTD Stage: Capture
        Use when: Capturing multiple items at once (meeting notes, braindump, etc.)

        Args:
            items: List of items to capture (1-50). Each has title (required), notes, when, tags, deadline, checklist.
            default_when: Default schedule for items without an explicit 'when' value.
        """
        if ctx:
            await ctx.report_progress(
                progress=0, total=len(items), message="Preparing capture"
            )

        if not items:
            _error_result("items cannot be empty")
        if len(items) > 50:
            _error_result(
                f"Too many items ({len(items)}). Maximum is 50. Split into multiple calls."
            )

        try:
            _ensure_things_running()

            # Collect all tags and ensure they exist
            all_tags = set()
            for item in items:
                if item.tags:
                    validate_tag_names(item.tags)
                    all_tags.update(item.tags)
            if all_tags:
                ensure_tags_exist(list(all_tags))

            # Build todo objects for JSON API
            todo_objects = []
            for item in items:
                effective_when = item.when or default_when
                todo_obj = build_todo_object(
                    title=item.title,
                    notes=item.notes,
                    when=effective_when,
                    deadline=item.deadline,
                    tags=item.tags,
                    checklist_items=item.checklist,
                )
                todo_objects.append(todo_obj)

            # Single JSON URL scheme call for all items
            since = time.time() - 1
            success = execute_json(todo_objects)
            if not success:
                _error_result("Failed to create items via Things JSON API")

            if ctx:
                await ctx.report_progress(
                    progress=len(items), total=len(items), message="Capture complete"
                )

            # Record each item in the write overlay for read-your-writes
            # consistency (CDI-1255): the JSON URL scheme returns no UUIDs and
            # Things may not flush to SQLite immediately, so same-session reads
            # would otherwise miss these freshly captured items.
            for item in items:
                record_write(
                    item.title,
                    when=item.when or default_when,
                    tags=item.tags,
                    notes=item.notes,
                )

            titles = [item.title for item in items]
            # CDI-1588: the JSON URL scheme returns no UUIDs; read the rows back.
            found = await db.read_back(titles, since)
            thing_ids, unapplied = [], {}
            text_body = f"Captured {len(items)} items"
            if default_when:
                text_body += f" (default schedule: {default_when})"
            text_body += ":\n"
            for item in items:
                row = found.get(item.title)
                _, rb = readback(
                    row,
                    tags=item.tags,
                    when=item.when or default_when,
                    deadline=item.deadline,
                    checklist=item.checklist,
                )
                thing_ids.append(row["uuid"] if row else None)
                if rb.get("unapplied"):
                    unapplied[item.title] = rb["unapplied"]
                text_body += f"- {item.title}"
                text_body += f" ({row['uuid']})\n" if row else " (not yet confirmed)\n"
                for miss in unapplied.get(item.title, []):
                    text_body += f"  NOT applied: {miss}\n"

            summary = f"Captured {len(items)} items."
            pending = thing_ids.count(None)
            if pending:
                summary += f" {pending} not yet confirmed in Things (no thing_id yet)."
            if unapplied:
                summary += f" {len(unapplied)} with fields NOT applied."

            # succeeded_ids keeps titles as proxy IDs (unchanged contract);
            # meta.thing_ids carries the real UUIDs in item order.
            return bulk_result(
                requested=len(items),
                succeeded_ids=titles,
                failed_ids=[],
                errors=[],
                summary=summary,
                text=text_body,
                meta={
                    "default_when": default_when,
                    "thing_ids": thing_ids,
                    "unapplied": unapplied,
                },
            )

        except ToolError:
            raise
        except Exception:
            logger.error("Error in bulk-capture", exc_info=True)
            _error_result("Failed to bulk capture. Check server logs for details.")

    @mcp.tool(
        name="bulk-complete",
        annotations=TOOL_ANNOTATIONS["bulk-complete"],
        tags=tags_for("bulk-complete"),
        timeout=WRITE_TIMEOUT,
        output_schema=output_schema_for(ToolEnvelope[BulkResult]),
    )
    async def bulk_complete(
        task_ids: Annotated[list[str] | None, Field(max_length=50)] = None,
        task_title: str | None = None,
        completion_notes: str | None = None,
        ctx: Context = None,
    ) -> ToolResult:
        """[tasks-gtd] Mark one or more tasks complete. Replaces complete-task.

        GTD Stage: Engage
        Use when: Finishing a task, or several at once (end-of-day cleanup).

        Args:
            task_ids: Task UUIDs to complete (1-50).
            task_title: Instead of task_ids: a title fragment that matches
                exactly one open task. Several matches return the list.
            completion_notes: Notes appended to each task before completing.
        """
        if not task_ids and not task_title:
            raise ToolError("Provide task_ids or task_title.")
        if not task_ids:
            from .tools_gtd_organize import _resolve_task_by_title

            task_ids = [_resolve_task_by_title(task_title)]
        if ctx:
            await ctx.report_progress(
                progress=0, total=len(task_ids), message="Completing tasks"
            )

        validate_uuid_list(task_ids)

        try:
            _ensure_things_running()
            titles = _prefetch_titles(task_ids)

            note_checks = {}
            if completion_notes:
                note = f"\n[Completed] {completion_notes}"
                updates = []
                for tid in dict.fromkeys(task_ids):
                    before = things.get(tid) or {}
                    if before:  # an unknown id must not spoil the list for the rest
                        kind = "project" if before.get("type") == "project" else "to-do"
                        updates.append(build_update(tid, {"append-notes": note}, kind))
                    note_checks[tid] = partial(
                        _not_shown,
                        TaskChange(task_id=tid, add_notes=note),
                        None,
                        before,
                    )
                if updates and not execute_json(updates):
                    _error_result(
                        "The notes could not be sent to Things; no task was completed."
                    )

            done, errors = await _set_status(task_ids, "complete")
            notes_missing = await _read_changes(note_checks) if note_checks else {}

            if ctx:
                await ctx.report_progress(
                    progress=len(task_ids),
                    total=len(task_ids),
                    message="Tasks completed",
                )

            # Track triage actions
            for tid in done:
                try:
                    triage_tracker.record(
                        task_id=tid,
                        task_title=titles.get(tid, ""),
                        action="completed",
                        action_details={"bulk": True},
                    )
                except Exception:
                    pass

            return _status_result(
                "complete",
                done,
                errors,
                titles,
                retry="Retry without completion_notes: those were already sent."
                if completion_notes
                else "Retrying is safe.",
                notes_missing=list(notes_missing),
            )

        except ToolError:
            raise
        except Exception:
            logger.error("Error in bulk-complete", exc_info=True)
            _error_result("Failed to bulk complete. Check server logs for details.")

    @mcp.tool(
        name="bulk-cancel",
        annotations=TOOL_ANNOTATIONS["bulk-cancel"],
        tags=tags_for("bulk-cancel"),
        timeout=WRITE_TIMEOUT,
        output_schema=output_schema_for(ToolEnvelope[BulkResult]),
    )
    async def bulk_cancel(
        task_ids: list[str] = Field(..., min_length=1, max_length=50),
        ctx: Context = None,
    ) -> ToolResult:
        """[tasks-gtd] Cancel multiple tasks in one call. Batch version of modify-task(canceled=True).

        GTD Stage: Engage
        Use when: Canceling several tasks at once (cleanup, scope change).

        Args:
            task_ids: List of task UUIDs to cancel (1-50).
        """
        if ctx:
            await ctx.report_progress(
                progress=0, total=len(task_ids), message="Canceling tasks"
            )

        validate_uuid_list(task_ids)

        try:
            _ensure_things_running()
            titles = _prefetch_titles(task_ids)

            done, errors = await _set_status(task_ids, "cancel")

            if ctx:
                await ctx.report_progress(
                    progress=len(task_ids),
                    total=len(task_ids),
                    message="Tasks canceled",
                )

            for tid in done:
                try:
                    triage_tracker.record(
                        task_id=tid,
                        task_title=titles.get(tid, ""),
                        action="canceled",
                        action_details={"bulk": True},
                    )
                except Exception:
                    pass

            return _status_result("cancel", done, errors, titles)

        except ToolError:
            raise
        except Exception:
            logger.error("Error in bulk-cancel", exc_info=True)
            _error_result("Failed to bulk cancel. Check server logs for details.")

    @mcp.tool(
        name="bulk-modify",
        annotations=TOOL_ANNOTATIONS["bulk-modify"],
        tags=tags_for("bulk-modify"),
        timeout=WRITE_TIMEOUT,
        output_schema=output_schema_for(ToolEnvelope[BulkResult]),
    )
    async def bulk_modify(
        task_ids: Annotated[list[str] | None, Field(max_length=50)] = None,
        when: str | None = None,
        add_tags: list[str] | None = None,
        project: str | None = None,
        area: str | None = None,
        changes: Annotated[list[TaskChange] | None, Field(max_length=50)] = None,
        ctx: Context = None,
    ) -> ToolResult:
        """[tasks-gtd] Modify multiple tasks in one call: one change for all, or a different change per task.

        GTD Stage: Organize
        Use when: Moving, tagging, rescheduling or adding notes to several tasks.
        One change for all: task_ids plus when, add_tags, project or area.
        A different change per task: changes, and nothing else.

        The tasks are read back. meta.unconfirmed lists what Things does not show
        yet: that change was sent, so look before you send it again. Things ignores
        dates on its own repeating to-dos.

        Args:
            task_ids: List of task UUIDs that all get the same change (1-50).
            when: Reschedule all tasks (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD).
                Add @HH:MM for a reminder at that time (2026-11-14@09:00, tomorrow@08:30);
                a plain date keeps an existing reminder, anytime/someday removes it.
            add_tags: Tags to add to all tasks (e.g. ["@computer"]).
            project: Move all tasks to this project (name or UUID). Mutually exclusive with area.
            area: Move all tasks to this area (name or UUID). Mutually exclusive with project.
            changes: Instead of the above: one entry per task (1-50), each with task_id and any of
                add_notes, when, deadline, add_tags, project, area.
        """
        shared = {"when": when, "add_tags": add_tags, "project": project, "area": area}
        if changes:
            if task_ids or any(shared.values()):
                _error_result(
                    "Use changes on its own, or task_ids with one change for all."
                )
        else:
            validate_uuid_list(task_ids)
            # Each task once: a repeated id is the same change again
            changes = [TaskChange(task_id=t, **shared) for t in dict.fromkeys(task_ids)]
        ids = [change.task_id for change in changes]
        validate_uuid_list(ids, "changes" if not task_ids else "task_ids")
        if len(set(ids)) < len(ids):
            _error_result("A task is listed twice in changes; give it one entry.")
        for change in changes:
            _check_change(change)

        try:
            if ctx:
                await ctx.report_progress(
                    progress=0, total=len(ids), message="Modifying tasks"
                )
            _ensure_things_running()

            all_tags = dict.fromkeys(t for c in changes for t in c.add_tags or [])
            if all_tags:
                ensure_tags_exist(list(all_tags))

            # One JSON update list, so one URL however many tasks
            resolve = cache(resolve_list_id)
            updates, checks = [], {}
            errors: list[BulkItemError] = []

            def fail(task_id: str, reason: str) -> None:
                errors.append(
                    BulkItemError(task_id=task_id, action="modify", reason=reason)
                )

            titles = {}
            for change in changes:
                list_id = None
                if change.project:
                    list_id = resolve(change.project, "project")
                elif change.area:
                    list_id = resolve(change.area, "area")
                before = things.get(change.task_id) or {}
                titles[change.task_id] = before.get("title", change.task_id)
                if before.get("type") != "to-do":
                    # Not sent: Things ignores a to-do update for anything else
                    kind = before.get("type")
                    fail(
                        change.task_id,
                        f"Not a to-do but of type {kind}; see modify-project"
                        if kind
                        else "No to-do with this id",
                    )
                    continue
                updates.append(
                    build_update(
                        change.task_id,
                        {
                            "append-notes": change.add_notes,
                            "when": change.when,
                            "deadline": change.deadline and change.deadline.isoformat(),
                            "add-tags": change.add_tags,
                            "list-id": list_id,
                        },
                    )
                )
                checks[change.task_id] = partial(_not_shown, change, list_id, before)

            sent = bool(updates) and execute_json(updates)
            unconfirmed = await _read_changes(checks)
            done = [tid for tid in checks if tid not in unconfirmed]
            if not sent:
                for tid in unconfirmed:
                    fail(tid, "The change could not be sent to Things")
                unconfirmed = {}
            if not done and not unconfirmed:
                reasons = dict.fromkeys(e.reason for e in errors)
                _error_result(f"No task was modified. {'; '.join(reasons)}.")
            if ctx:
                await ctx.report_progress(
                    progress=len(ids), total=len(ids), message="Tasks modified"
                )

            summary = f"Modified {len(done)}/{len(ids)} tasks"
            text_body = summary
            if task_ids:
                text_body += f": {', '.join(_describe(changes[0]))}."
            else:
                text_body += ":\n" + "\n".join(
                    f"- {titles[c.task_id]}: {', '.join(_describe(c))}"
                    for c in changes
                    if c.task_id in done
                )
            if unconfirmed:
                summary += f"; {len(unconfirmed)} sent but not confirmed yet"
                text_body += (
                    "\nSent, but Things does not show it yet. Look before you send "
                    "it again:\n"
                ) + "\n".join(
                    f"- {titles[tid]} ({tid}): {', '.join(misses)}"
                    for tid, misses in unconfirmed.items()
                )
            if errors:
                summary += f"; {len(errors)} failed"
                text_body += "\nNot modified:\n" + "\n".join(
                    f"- {titles[e.task_id]} ({e.task_id}): {e.reason}" for e in errors
                )
            return bulk_result(
                requested=len(ids),
                succeeded_ids=done,
                failed_ids=[e.task_id for e in errors],
                errors=errors,
                summary=f"{summary}.",
                text=text_body,
                by_action={"modify": len(done)},
                meta={
                    "changes": _describe(changes[0]) if task_ids else None,
                    "unconfirmed": unconfirmed,
                },
            )

        except ToolError:
            raise
        except Exception:
            logger.error("Error in bulk-modify", exc_info=True)
            _error_result("Failed to bulk modify. Check server logs for details.")

    @mcp.tool(
        name="bulk-triage",
        annotations=TOOL_ANNOTATIONS["bulk-triage"],
        tags=tags_for("bulk-triage"),
        timeout=60,
        output_schema=output_schema_for(ToolEnvelope[BulkResult]),
    )
    async def bulk_triage(
        decisions: list[TriageDecision] = Field(..., min_length=1, max_length=100),
        ctx: Context = None,
    ) -> ToolResult:
        """[tasks-gtd] Process multiple inbox decisions in one call. Use after process-inbox(all=True).

        GTD Stage: Clarify + Organize
        Use when: You have reviewed all inbox items and want to submit all decisions at once.
        Replaces the one-at-a-time loop of process-inbox + action tool per item.

        Performance: complete/cancel actions are O(1) via single AppleScript.
        defer/schedule/delegate are O(N) URL opens but still only 1 MCP round-trip.

        Args:
            decisions: List of triage decisions (1-100). Each has task_id, action, and action-specific fields.
        """
        if not decisions:
            _error_result("decisions cannot be empty")

        try:
            _ensure_things_running()

            # Validate all task_ids
            all_ids = [d.task_id for d in decisions]
            validate_uuid_list(all_ids, max_length=100)

            # Group by action type
            completes = [d for d in decisions if d.action == "complete"]
            cancels = [d for d in decisions if d.action == "cancel"]
            defers = [d for d in decisions if d.action == "defer"]
            schedules = [d for d in decisions if d.action == "schedule"]
            delegates = [d for d in decisions if d.action == "delegate"]
            assigns = [d for d in decisions if d.action == "assign"]

            results = {"processed": 0, "failed": 0, "failures": []}
            succeeded_ids: list[str] = []
            failed_ids: list[str] = []
            errors: list[BulkItemError] = []
            titles = _prefetch_titles(all_ids)

            # Progress tracking: batched complete/cancel count as one step each;
            # the per-item URL-scheme actions report incremental progress.
            total_steps = len(decisions)
            done_steps = 0

            async def _tick(amount: int = 1, message: str = "") -> None:
                nonlocal done_steps
                done_steps += amount
                if ctx:
                    await ctx.report_progress(
                        progress=min(done_steps, total_steps),
                        total=total_steps,
                        message=message or f"Triaged {done_steps}/{total_steps}",
                    )

            # Complete and cancel: one AppleScript each
            for action, group in (("complete", completes), ("cancel", cancels)):
                if not group:
                    continue
                done, not_done = await _set_status([d.task_id for d in group], action)
                results["processed"] += len(done)
                succeeded_ids += done
                for tid in done:
                    with suppress(Exception):
                        triage_tracker.record(
                            task_id=tid,
                            task_title=titles.get(tid, ""),
                            action=_STATUS[action],
                            action_details={"bulk_triage": True},
                        )
                if not_done:
                    results["failed"] += len(not_done)
                    results["failures"].append(
                        {
                            "action": action,
                            "count": len(not_done),
                            "reason": not_done[0].reason,
                        }
                    )
                    failed_ids += [e.task_id for e in not_done]
                    errors += not_done
                await _tick(len(group), f"{action.capitalize()} batch processed")

            # Defer/schedule (individual URL scheme calls)
            for d in defers + schedules:
                await _tick(message=f"{d.action.capitalize()} item")
                try:
                    # Append notes if provided
                    if d.notes:
                        url = update_todo(id=d.task_id, append_notes=f"\n{d.notes}")
                        execute_url(url)

                    when_value = d.when
                    if d.action == "defer" and when_value == "someday":
                        when_value = "someday"
                    url = update_todo(id=d.task_id, when=when_value)
                    if execute_url(url):
                        results["processed"] += 1
                        succeeded_ids.append(d.task_id)
                        triage_tracker.record(
                            task_id=d.task_id,
                            task_title=titles.get(d.task_id, ""),
                            action=f"{d.action}d",
                            action_details={"when": d.when, "bulk_triage": True},
                        )
                    else:
                        results["failed"] += 1
                        results["failures"].append(
                            {
                                "task_id": d.task_id,
                                "action": d.action,
                                "reason": "URL scheme failed",
                            }
                        )
                        failed_ids.append(d.task_id)
                        errors.append(
                            BulkItemError(
                                task_id=d.task_id,
                                action=d.action,
                                reason="URL scheme failed",
                            )
                        )
                except Exception as e:
                    results["failed"] += 1
                    results["failures"].append(
                        {"task_id": d.task_id, "action": d.action, "reason": str(e)}
                    )
                    failed_ids.append(d.task_id)
                    errors.append(
                        BulkItemError(
                            task_id=d.task_id,
                            action=d.action,
                            reason=str(e),
                        )
                    )

            # Delegate (individual URL scheme calls — adds waiting-for tag + notes)
            for d in delegates:
                await _tick(message="Delegating item")
                try:
                    ensure_tags_exist(["waiting-for"])
                    delegate_notes = f"Delegated to: {d.delegated_to}"
                    if d.notes:
                        delegate_notes += f"\n{d.notes}"
                    url = update_todo(
                        id=d.task_id,
                        append_notes=f"\n{delegate_notes}",
                        add_tags=["waiting-for"],
                    )
                    if execute_url(url):
                        results["processed"] += 1
                        succeeded_ids.append(d.task_id)
                        triage_tracker.record(
                            task_id=d.task_id,
                            task_title=titles.get(d.task_id, ""),
                            action="delegated",
                            action_details={
                                "delegated_to": d.delegated_to,
                                "bulk_triage": True,
                            },
                        )
                    else:
                        results["failed"] += 1
                        results["failures"].append(
                            {
                                "task_id": d.task_id,
                                "action": "delegate",
                                "reason": "URL scheme failed",
                            }
                        )
                        failed_ids.append(d.task_id)
                        errors.append(
                            BulkItemError(
                                task_id=d.task_id,
                                action="delegate",
                                reason="URL scheme failed",
                            )
                        )
                except Exception as e:
                    results["failed"] += 1
                    results["failures"].append(
                        {"task_id": d.task_id, "action": "delegate", "reason": str(e)}
                    )
                    failed_ids.append(d.task_id)
                    errors.append(
                        BulkItemError(
                            task_id=d.task_id,
                            action="delegate",
                            reason=str(e),
                        )
                    )

            # Assign to project (individual convert-to-project calls)
            for d in assigns:
                await _tick(message="Assigning item to a project")
                try:
                    from .url_scheme import add_project_with_tasks

                    task = things.get(d.task_id)
                    if not task:
                        results["failed"] += 1
                        results["failures"].append(
                            {
                                "task_id": d.task_id,
                                "action": "assign",
                                "reason": "Task not found",
                            }
                        )
                        failed_ids.append(d.task_id)
                        errors.append(
                            BulkItemError(
                                task_id=d.task_id,
                                action="assign",
                                reason="Task not found",
                            )
                        )
                        continue

                    # Create project from task
                    url = add_project_with_tasks(
                        title=task.get("title", "New Project"),
                        tasks=[],
                        notes=task.get("notes"),
                        tags=task.get("tags"),
                        area=task.get("area_title"),
                    )
                    if execute_url(url):
                        # Cancel original task
                        cancel_url = update_todo(id=d.task_id, canceled=True)
                        execute_url(cancel_url)
                        results["processed"] += 1
                        succeeded_ids.append(d.task_id)
                        triage_tracker.record(
                            task_id=d.task_id,
                            task_title=titles.get(d.task_id, ""),
                            action="converted-to-project",
                            action_details={"bulk_triage": True},
                        )
                    else:
                        results["failed"] += 1
                        results["failures"].append(
                            {
                                "task_id": d.task_id,
                                "action": "assign",
                                "reason": "Failed to create project",
                            }
                        )
                        failed_ids.append(d.task_id)
                        errors.append(
                            BulkItemError(
                                task_id=d.task_id,
                                action="assign",
                                reason="Failed to create project",
                            )
                        )
                except Exception as e:
                    results["failed"] += 1
                    results["failures"].append(
                        {"task_id": d.task_id, "action": "assign", "reason": str(e)}
                    )
                    failed_ids.append(d.task_id)
                    errors.append(
                        BulkItemError(
                            task_id=d.task_id,
                            action="assign",
                            reason=str(e),
                        )
                    )

            # Build summary
            action_counts: dict[str, int] = {}
            for d in decisions:
                action_counts[d.action] = action_counts.get(d.action, 0) + 1

            output = f"Triaged {results['processed']}/{len(decisions)} items"
            if results["failed"] > 0:
                output += f" ({results['failed']} failed)"
            output += ":\n"
            for action, count in action_counts.items():
                output += f"- {action}: {count}\n"

            if results["failures"]:
                output += "\nFailures:\n"
                for f in results["failures"]:
                    if "task_id" in f:
                        output += (
                            f"- {f['action']} "
                            f"{titles.get(f['task_id'], f['task_id'])}: "
                            f"{f['reason']}\n"
                        )
                    else:
                        output += (
                            f"- {f['action']} ({f['count']} items): {f['reason']}\n"
                        )

            return bulk_result(
                requested=len(decisions),
                succeeded_ids=succeeded_ids,
                failed_ids=failed_ids,
                errors=errors,
                summary=(
                    f"Triaged {results['processed']}/{len(decisions)} items"
                    + (f" ({results['failed']} failed)" if results["failed"] else "")
                    + "."
                ),
                text=output,
                by_action=action_counts,
            )

        except ToolError:
            raise
        except Exception:
            logger.error("Error in bulk-triage", exc_info=True)
            _error_result("Failed to bulk triage. Check server logs for details.")
