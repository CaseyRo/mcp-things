import json
import logging
import platform
import random
import re
import subprocess
import time
import urllib.parse
import webbrowser
from typing import Any

from .utils import app_state, circuit_breaker, is_things_running, rate_limiter

logger = logging.getLogger(__name__)


def _sanitize_url_for_logging(url: str) -> str:
    """Remove auth-token value from URL before logging."""
    return re.sub(r"(auth-token=)[^&\"]+", r"\1[REDACTED]", url)


def launch_things() -> bool:
    """Launch Things app if not already running.

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        if is_things_running():
            return True

        subprocess.run(
            ["open", "-a", "Things3"], capture_output=True, text=True, check=False
        )

        # Give Things time to launch
        time.sleep(2)

        return is_things_running()
    except Exception as e:
        logger.error(f"Error launching Things: {e!s}")
        return False


def _open_url_background(url: str) -> bool:
    """Open a URL in the background using ``open -g`` on macOS.

    Uses a direct subprocess call (no shell interpretation) to avoid
    injection risks.
    """
    if platform.system() != "Darwin":
        return False

    try:
        result = subprocess.run(
            ["open", "-g", url],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.error("open -g failed (exit %d)", result.returncode)
            return False
        return True
    except FileNotFoundError:
        logger.warning("'open' command not found; falling back to webbrowser")
        return False
    except Exception as e:
        logger.error("Error running open -g: %s", type(e).__name__)
        return False


def execute_url(url: str) -> bool:
    """Execute a Things URL by opening it in the default browser.
    Returns True if successful, False otherwise.
    """
    # Ensure any + signs in the URL are replaced with %20
    url = url.replace("+", "%20")

    # Log the URL for debugging
    logger.debug("Executing URL: %s", _sanitize_url_for_logging(url))

    # Apply rate limiting
    rate_limiter.wait_if_needed()

    # Check if circuit breaker allows the operation
    if not circuit_breaker.allow_operation():
        logger.warning("Circuit breaker is open, blocking operation")
        return False

    try:
        # Check if Things is running, attempt to launch if not. The tool that got us
        # here has just checked too, so this normally costs nothing.
        if not app_state.update_app_state():
            logger.info("Things is not running, attempting to launch")
            if not launch_things():
                logger.error("Failed to launch Things")
                circuit_breaker.record_failure()
                return False

        # Execute the URL - prefer osascript in the background on macOS
        result = _open_url_background(url)
        if not result:
            result = webbrowser.open(url)

        if not result:
            circuit_breaker.record_failure()
            logger.error("Failed to open URL: %s", _sanitize_url_for_logging(url))
            return False

        # Add a small delay to allow Things time to process the command
        # Add jitter to prevent thundering herd problem
        delay = 0.5 + random.uniform(0, 0.2)  # 0.5-0.7 seconds
        time.sleep(delay)

        circuit_breaker.record_success()
        return True
    except Exception:
        logger.error("Failed to execute URL: %s", _sanitize_url_for_logging(url))
        circuit_breaker.record_failure()
        return False


def execute_xcallback_url(action: str, params: dict[str, Any]) -> bool:
    """Execute a Things X-Callback-URL.

    Args:
        action: The X-Callback action to perform
        params: Parameters for the action

    Returns:
        bool: True if successful, False otherwise
    """
    # The correct format for Things URLs (no 'x-callback-url/' prefix)
    base_url = "things:///"

    # Add callback parameters, but only if we need them
    # For now, avoid using callbacks since we don't have a handler for them
    callback_params = params.copy()

    # Don't add callback URLs - this avoids the "no application set to open URL" error
    # If we need callbacks later, we'd need to register a URL handler for our app

    # Construct URL - action is part of the path (not a separate query parameter)
    url = f"{base_url}{action}?{urllib.parse.urlencode(callback_params)}"

    logger.debug("Executing xcallback URL: %s", _sanitize_url_for_logging(url))

    return execute_url(url)


def construct_url(command: str, params: dict[str, Any]) -> str:
    """Construct a Things URL from command and parameters."""
    # Use parameters as provided. urllib.parse.quote will handle encoding of
    # spaces and literal plus signs correctly (" " -> "%20", "+" -> "%2B").

    # Start with base URL
    url = f"things:///{command}"

    # Get authentication token if needed - applies to all commands to ensure reliability
    try:
        # Import here to avoid circular imports
        from . import config

        # Get token from config system
        token = config.get_things_auth_token()

        if token:
            # Add token to all params for consistent behavior
            params["auth-token"] = token
            logger.debug(f"Auth token from config used for {command} operation")
        else:
            logger.warning(
                "No Things auth token found in config. URL may not work without a token."
            )
            # Note: We continue without a token, which may cause the operation to fail
    except Exception as e:
        logger.error(f"Error getting auth token: {e!s}")
        # Continue without token - the operation may fail

    # Disable JSON API for now as it's causing formatting issues
    # JSON API is currently experimental and unreliable
    # We'll use the standard URL scheme instead which is more reliable
    use_json_api = False

    if False and command in ["add"] and use_json_api:
        # This code is disabled but kept for reference
        logger.info("JSON API is currently disabled due to formatting issues")
        pass

    # Standard URL scheme encoding
    if params:
        encoded_params = []
        for key, value in params.items():
            if value is None:
                continue
            # Handle boolean values
            if isinstance(value, bool):
                value = str(value).lower()
            # Handle lists (for tags, checklist items etc)
            elif isinstance(value, list) and key == "tags":
                # Important: Tags are sensitive to formatting in Things URL scheme
                # Based on testing, using a simple comma-separated list without spaces works best
                encoded_tags = []
                for tag in value:
                    # Ensure tag is properly encoded as string
                    tag_str = str(tag).strip()
                    if tag_str:  # Only add non-empty tags
                        encoded_tags.append(tag_str)

                # Only include non-empty tag lists
                if encoded_tags:
                    # Join with commas - Things expects comma-separated tags without spaces between commas
                    # Use a simple comma with no spacing for maximum compatibility
                    value = ",".join(encoded_tags)
                else:
                    # If no valid tags, don't include this parameter
                    continue
            # Handle other lists
            elif isinstance(value, list):
                value = ",".join(str(v) for v in value)

            # Encode the value. urllib.parse.quote will encode spaces as %20 and
            # preserve literal plus signs by converting them to %2B.
            encoded_value = urllib.parse.quote(str(value), safe="")
            encoded_params.append(f"{key}={encoded_value}")

        url += "?" + "&".join(encoded_params)

    logger.debug("Constructed Things URL: %s", _sanitize_url_for_logging(url))
    return url


def should_use_json_api() -> bool:
    """Determine if the JSON API should be used based on Things version."""
    from .utils import detect_things_version

    version = detect_things_version()
    if not version:
        # Default to using JSON API if version can't be determined
        return True

    try:
        # Parse version string (e.g., '3.15.4')
        major, minor, _ = map(int, version.split("."))

        # JSON API is available in Things 3.4+
        return major > 3 or (major == 3 and minor >= 4)
    except Exception:
        # Default to standard URL scheme if version parsing fails
        return False


def add_todo(
    title: str,
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | None = None,
    checklist_items: list[str] | None = None,
    list_id: str | None = None,
    list_title: str | None = None,
    heading: str | None = None,
    completed: bool | None = None,
) -> str:
    """Construct URL to add a new todo."""
    params = {
        "title": title,
        "notes": notes,
        "when": when,
        "deadline": deadline,
        "checklist-items": "\n".join(checklist_items) if checklist_items else None,
        "list-id": list_id,
        "list": list_title,
        "heading": heading,
        "completed": completed,
    }

    # Handle tags separately since they need to be comma-separated
    if tags:
        params["tags"] = ",".join(tags)
    return construct_url("add", {k: v for k, v in params.items() if v is not None})


def add_project(
    title: str,
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | None = None,
    area_id: str | None = None,
    area_title: str | None = None,
    todos: list[str] | None = None,
) -> str:
    """Construct URL to add a new project."""
    params = {
        "title": title,
        "notes": notes,
        "when": when,
        "deadline": deadline,
        "area-id": area_id,
        "area": area_title,
        # Change todos to be newline separated
        "to-dos": "\n".join(todos) if todos else None,
    }

    # Handle tags separately since they need to be comma-separated
    if tags:
        params["tags"] = ",".join(tags)

    return construct_url(
        "add-project", {k: v for k, v in params.items() if v is not None}
    )


def update_todo(
    id: str,
    title: str | None = None,
    notes: str | None = None,
    prepend_notes: str | None = None,
    append_notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | str | None = None,
    add_tags: list[str] | str | None = None,
    checklist_items: list[str] | None = None,
    prepend_checklist_items: list[str] | None = None,
    append_checklist_items: list[str] | None = None,
    list_id: str | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
    heading: str | None = None,
    heading_id: str | None = None,
    duplicate: bool | None = None,
) -> str:
    """Construct URL to update an existing todo.

    Args:
        id: The UUID of the todo to update
        title: New title (replaces existing)
        notes: New notes (replaces existing)
        prepend_notes: Text to add before existing notes
        append_notes: Text to add after existing notes
        when: Schedule date (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD)
        deadline: Deadline date (YYYY-MM-DD)
        tags: Tags to set (replaces existing)
        add_tags: Tags to add without replacing existing ones
        checklist_items: Checklist items (replaces existing)
        prepend_checklist_items: Items to add at beginning of checklist
        append_checklist_items: Items to add at end of checklist
        list_id: UUID of project or area to move the task to
        completed: Mark as completed (false reopens a completed or canceled to-do)
        canceled: Mark as canceled
        heading: Title of a heading in the to-do's project to move it under
        heading_id: ID of that heading (takes precedence over heading)
        duplicate: Duplicate the to-do first and apply the update to the copy
    """
    params = {
        "id": id,
        "title": title,
        "notes": notes,
        "prepend-notes": prepend_notes,
        "append-notes": append_notes,
        "when": when,
        "deadline": deadline,
        "tags": tags,
        "add-tags": add_tags,
        "checklist-items": "\n".join(checklist_items) if checklist_items else None,
        "prepend-checklist-items": "\n".join(prepend_checklist_items)
        if prepend_checklist_items
        else None,
        "append-checklist-items": "\n".join(append_checklist_items)
        if append_checklist_items
        else None,
        "list-id": list_id,
        "heading": heading,
        "heading-id": heading_id,
        "completed": completed,
        "canceled": canceled,
        "duplicate": duplicate,
    }
    return construct_url("update", {k: v for k, v in params.items() if v is not None})


def update_project(
    id: str,
    title: str | None = None,
    notes: str | None = None,
    prepend_notes: str | None = None,
    append_notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | str | None = None,
    add_tags: list[str] | str | None = None,
    area_id: str | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
) -> str:
    """Construct URL to update an existing project.

    Args:
        id: The UUID of the project to update
        title: New title (replaces existing)
        notes: New notes (replaces existing)
        prepend_notes: Text to add before existing notes
        append_notes: Text to add after existing notes
        when: Schedule date
        deadline: Deadline date
        tags: Tags to set (replaces existing)
        add_tags: Tags to add without replacing existing ones
        area_id: UUID of area to move the project to
        completed: Mark as completed
        canceled: Mark as canceled
    """
    params = {
        "id": id,
        "title": title,
        "notes": notes,
        "prepend-notes": prepend_notes,
        "append-notes": append_notes,
        "when": when,
        "deadline": deadline,
        "tags": tags,
        "add-tags": add_tags,
        "area-id": area_id,
        "completed": completed,
        "canceled": canceled,
    }
    return construct_url(
        "update-project", {k: v for k, v in params.items() if v is not None}
    )


def show(
    id: str, query: str | None = None, filter_tags: list[str] | None = None
) -> str:
    """Construct URL to show a specific item or list."""
    params = {"id": id, "query": query, "filter": filter_tags}
    return construct_url("show", {k: v for k, v in params.items() if v is not None})


def search(query: str) -> str:
    """Construct URL to perform a search."""
    return construct_url("search", {"query": query})


# =============================================================================
# JSON API Support for Bulk Operations
# =============================================================================


def build_todo_object(
    title: str,
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | None = None,
    checklist_items: list[str | dict[str, Any]] | None = None,
    list_id: str | None = None,
    heading: str | None = None,
    heading_id: str | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
) -> dict[str, Any]:
    """Build a to-do object for the JSON API.

    Args:
        title: Task title (required)
        notes: Task notes
        when: Schedule (today, tomorrow, evening, anytime, someday, or date)
        deadline: Deadline date
        tags: List of tag names
        checklist_items: Checklist item titles, or item dicts from build_checklist_item
        list_id: UUID of project to add to
        heading: Name of heading within project
        heading_id: UUID of heading within project
        completed: Mark as completed
        canceled: Mark as canceled

    Returns:
        Dict suitable for Things JSON API
    """
    attributes: dict[str, Any] = {"title": title}

    if notes is not None:
        attributes["notes"] = notes
    if when is not None:
        attributes["when"] = when
    if deadline is not None:
        attributes["deadline"] = deadline
    if tags:
        attributes["tags"] = tags
    if checklist_items:
        attributes["checklist-items"] = [
            build_checklist_item(i) if isinstance(i, str) else i
            for i in checklist_items
        ]
    if list_id is not None:
        attributes["list-id"] = list_id
    if heading is not None:
        attributes["heading"] = heading
    if heading_id is not None:
        attributes["heading-id"] = heading_id
    if completed is not None:
        attributes["completed"] = completed
    if canceled is not None:
        attributes["canceled"] = canceled

    return {"type": "to-do", "attributes": attributes}


def build_project_object(
    title: str,
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | None = None,
    area_id: str | None = None,
    area: str | None = None,
    items: list[dict[str, Any]] | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
) -> dict[str, Any]:
    """Build a project object for the JSON API.

    Args:
        title: Project title (required)
        notes: Project notes
        when: Schedule
        deadline: Deadline date
        tags: List of tag names
        area_id: UUID of area to add to
        area: Name of area to add to
        items: List of to-do or heading objects to include in project
        completed: Mark as completed
        canceled: Mark as canceled

    Returns:
        Dict suitable for Things JSON API
    """
    attributes: dict[str, Any] = {"title": title}

    if notes is not None:
        attributes["notes"] = notes
    if when is not None:
        attributes["when"] = when
    if deadline is not None:
        attributes["deadline"] = deadline
    if tags:
        attributes["tags"] = tags
    if area_id is not None:
        attributes["area-id"] = area_id
    if area is not None:
        attributes["area"] = area
    if items:
        attributes["items"] = items
    if completed is not None:
        attributes["completed"] = completed
    if canceled is not None:
        attributes["canceled"] = canceled

    return {"type": "project", "attributes": attributes}


def build_heading_object(title: str, archived: bool | None = None) -> dict[str, Any]:
    """Build a heading object for the JSON API.

    Args:
        title: Heading title
        archived: Whether the heading is archived

    Returns:
        Dict suitable for Things JSON API
    """
    attributes: dict[str, Any] = {"title": title}
    if archived is not None:
        attributes["archived"] = archived
    return {"type": "heading", "attributes": attributes}


def build_checklist_item(
    title: str, completed: bool | None = None, canceled: bool | None = None
) -> dict[str, Any]:
    """Build a checklist item object for the JSON API.

    Args:
        title: Checklist item title
        completed: Whether the item is completed
        canceled: Whether the item is canceled

    Returns:
        Dict suitable for Things JSON API
    """
    attributes: dict[str, Any] = {"title": title}
    if completed is not None:
        attributes["completed"] = completed
    if canceled is not None:
        attributes["canceled"] = canceled
    return {"type": "checklist-item", "attributes": attributes}


def construct_json_url(items: list[dict[str, Any]]) -> str:
    """Construct a Things JSON URL for bulk operations.

    Args:
        items: List of to-do, project, or heading objects

    Returns:
        URL string for the Things JSON API
    """
    # Get auth token
    try:
        from . import config

        token = config.get_things_auth_token()
    except Exception:
        token = None

    # Serialize to JSON and URL-encode
    json_data = json.dumps(items, separators=(",", ":"))  # Compact JSON
    encoded_data = urllib.parse.quote(json_data, safe="")

    # Build URL
    url = f"things:///json?data={encoded_data}"
    if token:
        url += f"&auth-token={urllib.parse.quote(token, safe='')}"

    logger.debug(f"Constructed JSON URL with {len(items)} items")
    return url


def build_update(
    id: str, attributes: dict[str, Any], type: str = "to-do"
) -> dict[str, Any]:
    """An ``update`` operation for the JSON command; attributes that are None stay as they are.

    ``type`` must match the item: a project sent as a to-do is a silent no-op.
    """
    return {
        "type": type,
        "operation": "update",
        "id": id,
        "attributes": {k: v for k, v in attributes.items() if v is not None},
    }


def update_checklist_json(id: str, items: list[dict[str, Any]]) -> str:
    """JSON URL that replaces a to-do's whole checklist with ``items``.

    The URL and AppleScript commands cannot change one checklist item; the
    JSON ``update`` operation can, by resending the full list with per-item
    ``completed``/``canceled``. Things rewrites the checklist, so every item
    gets a new UUID.
    """
    return construct_json_url([build_update(id, {"checklist-items": items})])


def execute_json(items: list[dict[str, Any]]) -> bool:
    """Execute a Things JSON API request for bulk operations.

    Args:
        items: List of to-do, project, or heading objects, or `build_update` operations

    Returns:
        True if Things was handed the request, False otherwise
    """
    url = construct_json_url(items)
    return execute_url(url)


def add_project_with_tasks(
    title: str,
    tasks: list[dict[str, Any]],
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: list[str] | None = None,
    area: str | None = None,
    area_id: str | None = None,
    headings: dict[str, list[dict[str, Any]]] | None = None,
) -> str:
    """Construct JSON URL to create a project with tasks atomically.

    This uses the JSON API to create a project and its tasks in a single
    operation, ensuring atomicity.

    Args:
        title: Project title
        tasks: List of task dicts with 'title' and optional other fields
        notes: Project notes
        when: Project schedule
        deadline: Project deadline
        tags: Project tags
        area: Area name to add project to
        area_id: Area UUID to add project to
        headings: Dict mapping heading names to lists of tasks under that heading

    Returns:
        URL string for the Things JSON API
    """
    # Build project items (tasks and headings)
    items: list[dict[str, Any]] = []

    def todo(task: dict[str, Any]) -> dict[str, Any]:
        # `checklist` is the tool-facing key; `checklist_items` predates it.
        checklist = task.get("checklist") or task.get("checklist_items")
        if isinstance(checklist, str):  # tasks are untyped dicts: one per line
            checklist = checklist.splitlines()
        return build_todo_object(
            title=task.get("title", ""),
            notes=task.get("notes"),
            when=task.get("when"),
            deadline=task.get("deadline"),
            tags=task.get("tags"),
            checklist_items=checklist,
        )

    # Add tasks without headings first
    items.extend(todo(task) for task in tasks)

    # Add headings with their tasks
    if headings:
        for heading_name, heading_tasks in headings.items():
            items.append(build_heading_object(heading_name))
            items.extend(todo(task) for task in heading_tasks)

    # Build the project object with all items
    project = build_project_object(
        title=title,
        notes=notes,
        when=when,
        deadline=deadline,
        tags=tags,
        area=area,
        area_id=area_id,
        items=items,
    )

    return construct_json_url([project])
