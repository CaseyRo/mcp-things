#!/usr/bin/env python3
"""
Tag handler for Things MCP.
Ensures tags exist before applying them.
"""

import logging

from .applescript_bridge import escape_applescript_string, run_applescript
from .input_validation import validate_tag_names

logger = logging.getLogger(__name__)


def ensure_tags_exist(tags: list[str]) -> bool:
    """
    Ensure all tags exist in Things before using them.
    Creates missing tags using AppleScript.

    Args:
        tags: List of tag names to ensure exist

    Returns:
        bool: True if all tags exist or were created successfully
    """
    if not tags:
        return True

    validate_tag_names(tags)

    try:
        # Build AppleScript to check and create tags
        script_lines = ['tell application "Things3"', "  set failed to {}"]

        for tag in tags:
            # Escape quotes using AppleScript convention (doubled quotes)
            escaped_tag = escape_applescript_string(tag)

            # Check if tag exists, create if not
            script_lines.extend(
                [
                    f'  set tagName to "{escaped_tag}"',
                    "  set tagExists to false",
                    "  repeat with t in tags",
                    "    if name of t is tagName then",
                    "      set tagExists to true",
                    "      exit repeat",
                    "    end if",
                    "  end repeat",
                    "  if not tagExists then",
                    "    try",
                    "      make new tag with properties {name:tagName}",
                    '      log "Created tag: " & tagName',
                    "    on error number errNum",
                    "      set end of failed to errNum",
                    "    end try",
                    "  end if",
                ]
            )

        script_lines.extend(["  return failed", "end tell"])
        script = "\n".join(script_lines)

        # Execute the AppleScript using run_applescript for background execution support
        # Note: 'without activating' will be automatically added by run_applescript()
        result = run_applescript(script)

        # "" is success: the script returns only the error numbers of failed tags
        if result is False:
            # run_applescript already logged the error with its reason
            logger.warning(f"Failed to check {len(tags)} tag(s): AppleScript failed")
            return False
        if result:
            logger.error(
                f"Failed to create {len(result.split(','))} of {len(tags)} tag(s): "
                f"AppleScript error {result}"
            )
            return False

        logger.info(f"Ensured {len(tags)} tag(s) exist")
        return True

    except Exception as e:
        logger.error(f"Failed to check {len(tags)} tag(s): {type(e).__name__}")
        return False


def get_existing_tags() -> list[str]:
    """
    Get list of all existing tags in Things.

    Returns:
        List[str]: List of tag names
    """
    try:
        script = """tell application "Things3"
            set tagList to {}
            repeat with t in tags
                set end of tagList to name of t
            end repeat
            return tagList
        end tell"""

        # Execute the AppleScript using run_applescript for background execution support
        # Note: 'without activating' will be automatically added by run_applescript()
        result = run_applescript(script)

        if result:
            # Parse the output (comma-separated list)
            # result is already a string from run_applescript
            tags = [tag.strip() for tag in str(result).strip().split(",")]
            return tags

        return []

    except Exception as e:
        logger.error(f"Error getting existing tags: {e!s}")
        return []
