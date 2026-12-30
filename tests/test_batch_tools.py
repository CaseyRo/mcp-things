"""Unit tests for batch tools (bulk-capture, bulk-complete, bulk-cancel, bulk-modify, bulk-triage).

Tests cover:
- CaptureItem and TriageDecision Pydantic model validation
- bulk-capture: JSON URL scheme building and execution
- bulk-complete: AppleScript UUID loop for completion
- bulk-cancel: AppleScript UUID loop for cancellation
- bulk-modify: one JSON update list, read back per task
- bulk-triage: grouped action processing (AppleScript + URL scheme)
"""

from datetime import date, timedelta
from unittest import mock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from tests.conftest import create_mock_project, create_mock_todo, tool_text
from things_mcp.applescript_bridge import AppleScriptTimeout
from things_mcp.tools_batch import CaptureItem, TriageDecision

# ============================================================================
# Helpers
# ============================================================================


def _get_tool(mcp, name):
    """Get a tool function from the MCP server."""
    return mcp._local_provider._components[f"tool:{name}@"].fn


# ============================================================================
# 1. CaptureItem model tests
# ============================================================================


class TestCaptureItemModel:
    @pytest.mark.unit
    def test_valid_minimal(self):
        item = CaptureItem(title="Buy milk")
        assert item.title == "Buy milk"
        assert item.notes is None
        assert item.when is None
        assert item.tags is None
        assert item.deadline is None

    @pytest.mark.unit
    def test_valid_full(self):
        item = CaptureItem(
            title="Buy milk",
            notes="From the store",
            when="today",
            tags=["@errands"],
            deadline="2026-04-01",
        )
        assert item.title == "Buy milk"
        assert item.notes == "From the store"
        assert item.when == "today"
        assert item.tags == ["@errands"]
        assert item.deadline == "2026-04-01"

    @pytest.mark.unit
    def test_valid_when_values(self):
        for when_val in ["today", "tomorrow", "evening", "anytime", "someday"]:
            item = CaptureItem(title="Test", when=when_val)
            assert item.when == when_val

    @pytest.mark.unit
    def test_invalid_when_value(self):
        with pytest.raises(ValidationError):
            CaptureItem(title="Test", when="next-week")

    @pytest.mark.unit
    def test_missing_title(self):
        with pytest.raises(ValidationError):
            CaptureItem()


# ============================================================================
# 2. TriageDecision model tests
# ============================================================================


class TestTriageDecisionModel:
    @pytest.mark.unit
    def test_complete_valid(self):
        d = TriageDecision(task_id="test-uuid-001", action="complete")
        assert d.action == "complete"

    @pytest.mark.unit
    def test_cancel_valid(self):
        d = TriageDecision(task_id="test-uuid-001", action="cancel")
        assert d.action == "cancel"

    @pytest.mark.unit
    def test_defer_requires_when(self):
        with pytest.raises(ValidationError, match="when"):
            TriageDecision(task_id="test-uuid-001", action="defer")

    @pytest.mark.unit
    def test_defer_with_when(self):
        d = TriageDecision(task_id="test-uuid-001", action="defer", when="someday")
        assert d.when == "someday"

    @pytest.mark.unit
    def test_schedule_requires_when(self):
        with pytest.raises(ValidationError, match="when"):
            TriageDecision(task_id="test-uuid-001", action="schedule")

    @pytest.mark.unit
    def test_schedule_with_when(self):
        d = TriageDecision(task_id="test-uuid-001", action="schedule", when="tomorrow")
        assert d.when == "tomorrow"

    @pytest.mark.unit
    def test_delegate_requires_delegated_to(self):
        with pytest.raises(ValidationError, match="delegated_to"):
            TriageDecision(task_id="test-uuid-001", action="delegate")

    @pytest.mark.unit
    def test_delegate_with_delegated_to(self):
        d = TriageDecision(
            task_id="test-uuid-001", action="delegate", delegated_to="Alice"
        )
        assert d.delegated_to == "Alice"

    @pytest.mark.unit
    def test_assign_requires_project(self):
        with pytest.raises(ValidationError, match="project"):
            TriageDecision(task_id="test-uuid-001", action="assign")

    @pytest.mark.unit
    def test_assign_with_project(self):
        d = TriageDecision(
            task_id="test-uuid-001", action="assign", project="My Project"
        )
        assert d.project == "My Project"

    @pytest.mark.unit
    def test_invalid_action(self):
        with pytest.raises(ValidationError):
            TriageDecision(task_id="test-uuid-001", action="invalid")

    @pytest.mark.unit
    def test_missing_task_id(self):
        with pytest.raises(ValidationError):
            TriageDecision(action="complete")

    @pytest.mark.unit
    def test_optional_notes(self):
        d = TriageDecision(task_id="test-uuid-001", action="complete", notes="Done!")
        assert d.notes == "Done!"


# ============================================================================
# 3. bulk-capture tests
# ============================================================================


class TestBulkCapture:
    @pytest.fixture(autouse=True)
    def setup(self, mock_things, mock_utils, monkeypatch):
        self.things = mock_things
        self.mock_execute_json = mock.Mock(return_value=True)
        self.mock_ensure_tags = mock.Mock()
        self.mock_app_state = mock.Mock()
        self.mock_app_state.update_app_state = mock.Mock(return_value=True)
        monkeypatch.setattr(
            "things_mcp.tools_batch.execute_json", self.mock_execute_json
        )
        monkeypatch.setattr(
            "things_mcp.tools_batch.ensure_tags_exist", self.mock_ensure_tags
        )
        monkeypatch.setattr("things_mcp.tools_batch.app_state", self.mock_app_state)
        monkeypatch.setattr("things_mcp.tools_batch.things", self.things)
        from things_mcp.fast_server import mcp

        self.bulk_capture = _get_tool(mcp, "bulk-capture")

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_captures_multiple_items(self):
        items = [
            CaptureItem(title="Task A"),
            CaptureItem(title="Task B", notes="Some notes"),
            CaptureItem(title="Task C", when="today"),
        ]
        result = await self.bulk_capture(items=items)
        text = tool_text(result)
        assert "Captured 3 items" in text
        assert "Task A" in text
        assert "Task B" in text
        assert "Task C" in text
        envelope = result.structured_content
        assert envelope["data"]["requested"] == 3
        assert envelope["data"]["succeeded"] == 3
        self.mock_execute_json.assert_called_once()
        # Verify correct number of todo objects were built
        todo_objects = self.mock_execute_json.call_args[0][0]
        assert len(todo_objects) == 3

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_default_when_applied(self):
        items = [
            CaptureItem(title="No schedule"),
            CaptureItem(title="Has schedule", when="tomorrow"),
        ]
        result = await self.bulk_capture(items=items, default_when="today")
        assert "default schedule: today" in tool_text(result)
        self.mock_execute_json.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_tags_collected_and_ensured(self):
        items = [
            CaptureItem(title="A", tags=["@phone"]),
            CaptureItem(title="B", tags=["@computer", "@phone"]),
        ]
        await self.bulk_capture(items=items)
        # ensure_tags_exist should be called with all unique tags
        self.mock_ensure_tags.assert_called_once()
        called_tags = set(self.mock_ensure_tags.call_args[0][0])
        assert called_tags == {"@phone", "@computer"}

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_empty_items_error(self):
        with pytest.raises(ToolError, match="empty"):
            await self.bulk_capture(items=[])

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_execute_json_failure(self):
        self.mock_execute_json.return_value = False
        items = [CaptureItem(title="Will fail")]
        with pytest.raises(ToolError, match="Failed"):
            await self.bulk_capture(items=items)


# ============================================================================
# 4. bulk-complete tests
# ============================================================================


class TestBulkComplete:
    @pytest.fixture(autouse=True)
    def setup(self, mock_things, mock_utils, monkeypatch):
        self.things = mock_things
        self.mock_run_applescript = mock.Mock(return_value="ok")
        self.mock_app_state = mock.Mock()
        self.mock_app_state.update_app_state = mock.Mock(return_value=True)
        self.mock_triage_tracker = mock.Mock()
        monkeypatch.setattr(
            "things_mcp.tools_batch.run_applescript", self.mock_run_applescript
        )
        monkeypatch.setattr("things_mcp.tools_batch.app_state", self.mock_app_state)
        monkeypatch.setattr(
            "things_mcp.tools_batch.triage_tracker", self.mock_triage_tracker
        )
        monkeypatch.setattr("things_mcp.tools_batch.things", self.things)
        from things_mcp.fast_server import mcp

        self.bulk_complete = _get_tool(mcp, "bulk-complete")

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_completes_multiple_tasks(self):
        self.things.get.side_effect = [
            create_mock_todo(uuid_str="test-id-001", title="Task 1"),
            create_mock_todo(uuid_str="test-id-002", title="Task 2"),
        ]
        result = await self.bulk_complete(task_ids=["test-id-001", "test-id-002"])
        text = tool_text(result)
        assert "Completed 2 tasks" in text
        assert "Task 1" in text
        assert "Task 2" in text
        envelope = result.structured_content
        assert envelope["data"]["succeeded_ids"] == ["test-id-001", "test-id-002"]
        assert envelope["data"]["by_action"] == {"complete": 2}
        # Single AppleScript call with UUID loop
        self.mock_run_applescript.assert_called_once()
        script = self.mock_run_applescript.call_args[0][0]
        assert '"test-id-001"' in script
        assert '"test-id-002"' in script
        assert "completed" in script

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_tracks_triage_actions(self):
        self.things.get.side_effect = [
            create_mock_todo(uuid_str="test-id-001", title="Task 1"),
            create_mock_todo(uuid_str="test-id-002", title="Task 2"),
        ]
        await self.bulk_complete(task_ids=["test-id-001", "test-id-002"])
        assert self.mock_triage_tracker.record.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_applescript_failure(self, monkeypatch):
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0,))
        self.things.get.side_effect = [
            create_mock_todo(uuid_str="test-id-001", title="Task 1"),
        ]
        self.mock_run_applescript.return_value = False
        with pytest.raises(ToolError, match="Things shows none of the 1"):
            await self.bulk_complete(task_ids=["test-id-001"])

    @pytest.mark.asyncio
    @pytest.mark.unit
    @pytest.mark.parametrize("ended", [False, AppleScriptTimeout("late")])
    async def test_a_cut_off_script_is_read_back(self, monkeypatch, ended):
        """What the script did before it stopped counts, and only that."""
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0, 0))
        reads = {"test-id-001": 0, "test-id-002": 0}

        def get(tid):
            reads[tid] += 1
            # Things commits late: the prefetch and the first read-back miss it
            landed = tid == "test-id-001" and reads[tid] > 2
            return create_mock_todo(
                uuid_str=tid, title=tid, status="completed" if landed else "incomplete"
            )

        self.things.get.side_effect = get
        self.mock_run_applescript.side_effect = [ended]
        result = await self.bulk_complete(task_ids=["test-id-001", "test-id-002"])
        data = result.structured_content["data"]
        assert data["succeeded_ids"] == ["test-id-001"]
        assert data["failed_ids"] == ["test-id-002"]
        assert "does not show it as completed" in data["errors"][0]["reason"]
        assert "1 not completed" in result.structured_content["summary"]
        assert self.mock_triage_tracker.record.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_single_applescript_call(self):
        """Verify that even with many tasks, only one AppleScript call is made."""
        ids = [f"test-uuid-{i:03d}" for i in range(10)]
        self.things.get.side_effect = [
            create_mock_todo(uuid_str=tid, title=f"Task {i}")
            for i, tid in enumerate(ids)
        ]
        await self.bulk_complete(task_ids=ids)
        self.mock_run_applescript.assert_called_once()


# ============================================================================
# 5. bulk-cancel tests
# ============================================================================


class TestBulkCancel:
    @pytest.fixture(autouse=True)
    def setup(self, mock_things, mock_utils, monkeypatch):
        self.things = mock_things
        self.mock_run_applescript = mock.Mock(return_value="ok")
        self.mock_app_state = mock.Mock()
        self.mock_app_state.update_app_state = mock.Mock(return_value=True)
        self.mock_triage_tracker = mock.Mock()
        monkeypatch.setattr(
            "things_mcp.tools_batch.run_applescript", self.mock_run_applescript
        )
        monkeypatch.setattr("things_mcp.tools_batch.app_state", self.mock_app_state)
        monkeypatch.setattr(
            "things_mcp.tools_batch.triage_tracker", self.mock_triage_tracker
        )
        monkeypatch.setattr("things_mcp.tools_batch.things", self.things)
        from things_mcp.fast_server import mcp

        self.bulk_cancel = _get_tool(mcp, "bulk-cancel")

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_cancels_multiple_tasks(self):
        self.things.get.side_effect = [
            create_mock_todo(uuid_str="test-id-001", title="Task 1"),
            create_mock_todo(uuid_str="test-id-002", title="Task 2"),
        ]
        result = await self.bulk_cancel(task_ids=["test-id-001", "test-id-002"])
        text = tool_text(result)
        assert "Canceled 2 tasks" in text
        assert "Task 1" in text
        assert "Task 2" in text
        envelope = result.structured_content
        assert envelope["data"]["by_action"] == {"cancel": 2}
        self.mock_run_applescript.assert_called_once()
        script = self.mock_run_applescript.call_args[0][0]
        assert '"test-id-001"' in script
        assert '"test-id-002"' in script
        assert "canceled" in script

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_tracks_triage_actions(self):
        self.things.get.side_effect = [
            create_mock_todo(uuid_str="test-id-001", title="Task 1"),
        ]
        await self.bulk_cancel(task_ids=["test-id-001"])
        self.mock_triage_tracker.record.assert_called_once()
        call_kwargs = self.mock_triage_tracker.record.call_args[1]
        assert call_kwargs["action"] == "canceled"
        assert call_kwargs["action_details"]["bulk"] is True

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_applescript_failure(self, monkeypatch):
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0,))
        self.things.get.side_effect = [
            create_mock_todo(uuid_str="test-id-001", title="Task 1"),
        ]
        self.mock_run_applescript.return_value = False
        with pytest.raises(ToolError, match="Things shows none of the 1"):
            await self.bulk_cancel(task_ids=["test-id-001"])

    @pytest.mark.asyncio
    @pytest.mark.unit
    @pytest.mark.parametrize("ended", [False, AppleScriptTimeout("late")])
    async def test_a_cut_off_script_is_read_back(self, monkeypatch, ended):
        """What the script did before it stopped counts, and only that."""
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0, 0))
        reads = {"test-id-001": 0, "test-id-002": 0}

        def get(tid):
            reads[tid] += 1
            # Things commits late: the prefetch and the first read-back miss it
            landed = tid == "test-id-001" and reads[tid] > 2
            return create_mock_todo(
                uuid_str=tid, title=tid, status="canceled" if landed else "incomplete"
            )

        self.things.get.side_effect = get
        self.mock_run_applescript.side_effect = [ended]
        result = await self.bulk_cancel(task_ids=["test-id-001", "test-id-002"])
        data = result.structured_content["data"]
        assert data["succeeded_ids"] == ["test-id-001"]
        assert data["failed_ids"] == ["test-id-002"]
        assert "does not show it as canceled" in data["errors"][0]["reason"]
        assert "1 not canceled" in result.structured_content["summary"]
        assert self.mock_triage_tracker.record.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_single_applescript_call(self):
        ids = [f"test-uuid-{i:03d}" for i in range(5)]
        self.things.get.side_effect = [
            create_mock_todo(uuid_str=tid, title=f"Task {i}")
            for i, tid in enumerate(ids)
        ]
        await self.bulk_cancel(task_ids=ids)
        self.mock_run_applescript.assert_called_once()


# ============================================================================
# 6. bulk-modify tests
# ============================================================================


class FakeThings:
    """To-dos in memory; `send` stands in for execute_json and applies the updates."""

    def __init__(self, *rows):
        self.rows = {row["uuid"]: row for row in rows}
        self.sent = []  # one entry per URL
        self.ignores = set()  # (uuid, attribute) pairs Things does not apply
        self.frozen = set()  # uuids whose whole update Things ignores
        self.reachable = True

    def get(self, uuid):
        return self.rows.get(uuid)

    def send(self, updates):
        self.sent.append(updates)
        if not self.reachable:
            return False
        for update in updates:
            assert update["operation"] == "update"
            if update["id"] in self.frozen:
                continue
            row = dict(self.rows[update["id"]], modified="later")
            assert update["type"] == row["type"]  # a silent no-op in Things
            for key, value in update["attributes"].items():
                if (update["id"], key) in self.ignores:
                    continue
                if key == "append-notes":
                    row["notes"] = f"{row['notes']}\n{value}".strip()
                elif key == "add-tags":
                    row["tags"] = [*row["tags"], *value]
                elif key == "deadline":
                    row["deadline"] = value
                elif key == "list-id":
                    row["area" if value.startswith("area") else "project"] = value
                elif key == "when":
                    row.update(start="Anytime", start_date=None)
                    days = {"today": 0, "tomorrow": 1}
                    if value in days:
                        day = date.today() + timedelta(days[value])
                        row["start_date"] = day.isoformat()
                    elif value == "someday":
                        row["start"] = "Someday"
            self.rows[update["id"]] = row
        return True


class TestBulkModify:
    @pytest.fixture(autouse=True)
    def setup(self, mock_things, mock_utils, monkeypatch):
        self.db = FakeThings(
            *(
                create_mock_todo(uuid_str=f"test-id-00{n}", title=f"Task {n}")
                for n in (1, 2, 3)
            ),
            create_mock_project(uuid_str="project-001", title="My Project"),
        )
        mock_things.get.side_effect = self.db.get
        self.mock_ensure_tags = mock.Mock()
        self.mock_resolve_list_id = mock.Mock(
            side_effect=lambda name, kind: f"{kind}-{name}"
        )
        self.mock_app_state = mock.Mock()
        self.mock_app_state.update_app_state = mock.Mock(return_value=True)
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0, 0))
        monkeypatch.setattr("things_mcp.tools_batch.execute_json", self.db.send)
        monkeypatch.setattr(
            "things_mcp.tools_batch.ensure_tags_exist", self.mock_ensure_tags
        )
        monkeypatch.setattr(
            "things_mcp.tools_batch.resolve_list_id", self.mock_resolve_list_id
        )
        monkeypatch.setattr("things_mcp.tools_batch.app_state", self.mock_app_state)
        monkeypatch.setattr("things_mcp.tools_batch.things", mock_things)
        from things_mcp.fast_server import mcp

        self.mcp = mcp

    async def bulk_modify(self, **arguments):
        """Through the client, so the arguments are validated as in a real call."""
        async with Client(self.mcp) as client:
            return await client.call_tool("bulk-modify", arguments)

    async def test_modify_when(self):
        result = await self.bulk_modify(
            task_ids=["test-id-001", "test-id-002"], when="tomorrow"
        )
        text = tool_text(result)
        assert "Modified 2/2 tasks" in text
        assert "scheduled to tomorrow" in text
        envelope = result.structured_content
        assert envelope["data"]["succeeded"] == 2
        assert envelope["meta"] == {
            "changes": ["scheduled to tomorrow"],
            "unconfirmed": {},
        }

    async def test_modify_add_tags(self):
        result = await self.bulk_modify(
            task_ids=["test-id-001"], add_tags=["@computer"]
        )
        text = tool_text(result)
        assert "Modified 1/1 tasks" in text
        assert "tagged with @computer" in text
        self.mock_ensure_tags.assert_called_once_with(["@computer"])

    async def test_modify_project(self):
        result = await self.bulk_modify(
            task_ids=["test-id-001", "test-id-002"], project="My Project"
        )
        assert "moved to project" in tool_text(result)
        self.mock_resolve_list_id.assert_called_once_with("My Project", "project")

    async def test_modify_area(self):
        result = await self.bulk_modify(task_ids=["test-id-001"], area="Work")
        assert "moved to area" in tool_text(result)
        self.mock_resolve_list_id.assert_called_once_with("Work", "area")

    async def test_one_url_for_all_tasks(self):
        ids = ["test-id-001", "test-id-002", "test-id-003"]
        await self.bulk_modify(task_ids=ids, when="today")
        assert len(self.db.sent) == 1
        assert [update["id"] for update in self.db.sent[0]] == ids

    async def test_a_different_change_per_task(self):
        result = await self.bulk_modify(
            changes=[
                {"task_id": "test-id-001", "add_notes": "Called them"},
                # the names an id has in the results work too
                {"id": "test-id-002", "when": "someday", "deadline": "2027-02-01"},
                {"uuid": "test-id-003", "area": "Work", "add_tags": ["@phone"]},
            ]
        )
        assert self.db.sent == [
            [
                {
                    "type": "to-do",
                    "operation": "update",
                    "id": "test-id-001",
                    "attributes": {"append-notes": "Called them"},
                },
                {
                    "type": "to-do",
                    "operation": "update",
                    "id": "test-id-002",
                    "attributes": {"when": "someday", "deadline": "2027-02-01"},
                },
                {
                    "type": "to-do",
                    "operation": "update",
                    "id": "test-id-003",
                    "attributes": {"add-tags": ["@phone"], "list-id": "area-Work"},
                },
            ]
        ]
        data = result.structured_content["data"]
        assert data["succeeded_ids"] == ["test-id-001", "test-id-002", "test-id-003"]
        assert "- Task 1: note added" in tool_text(result)

    @pytest.mark.parametrize(
        ("attribute", "change", "shown"),
        [
            ("append-notes", {"add_notes": "Hi"}, "add_notes"),
            ("when", {"when": "tomorrow"}, "when"),
            ("when", {"when": "anytime"}, "when"),
            ("deadline", {"deadline": "2027-02-01"}, "deadline"),
            ("add-tags", {"add_tags": ["@phone"]}, "tags"),
            ("list-id", {"project": "P"}, "project"),
        ],
    )
    async def test_what_things_does_not_show_is_not_called_done_or_failed(
        self, attribute, change, shown
    ):
        self.db.ignores = {("test-id-002", attribute)}
        result = await self.bulk_modify(
            changes=[
                {"task_id": tid, **change} for tid in ("test-id-001", "test-id-002")
            ]
        )
        data, meta = (result.structured_content[k] for k in ("data", "meta"))
        assert data["succeeded_ids"] == ["test-id-001"]
        assert data["failed_ids"] == [] and data["failed"] == 0
        assert list(meta["unconfirmed"]) == ["test-id-002"]
        assert meta["unconfirmed"]["test-id-002"][0].startswith(shown)
        assert "1 sent but not confirmed" in result.structured_content["summary"]
        assert "Look before you send it again" in tool_text(result)

    async def test_the_same_note_twice_is_seen_twice(self):
        change = {"task_id": "test-id-001", "add_notes": "Called\n\nthem"}
        await self.bulk_modify(changes=[change])
        self.db.ignores = {("test-id-001", "append-notes")}
        result = await self.bulk_modify(changes=[change])
        assert "test-id-001" in result.structured_content["meta"]["unconfirmed"]

    async def test_a_free_form_date_needs_a_changed_row(self):
        """It cannot be compared, so Things must at least have touched the task."""
        self.db.frozen = {"test-id-002"}
        result = await self.bulk_modify(
            task_ids=["test-id-001", "test-id-002"], when="next monday"
        )
        assert result.structured_content["data"]["succeeded_ids"] == ["test-id-001"]
        assert list(result.structured_content["meta"]["unconfirmed"]) == ["test-id-002"]

    async def test_a_task_already_there_under_a_heading_counts(self):
        self.db.rows["heading-001"] = {
            "uuid": "heading-001",
            "type": "heading",
            "project": "project-P",
        }
        self.db.rows["test-id-001"]["heading"] = "heading-001"
        self.db.ignores = {("test-id-001", "list-id")}
        result = await self.bulk_modify(task_ids=["test-id-001"], project="P")
        assert result.structured_content["data"]["succeeded"] == 1

    async def test_only_known_to_dos_are_sent(self):
        result = await self.bulk_modify(
            task_ids=["test-id-001", "project-001", "missing-01"], when="today"
        )
        assert [u["id"] for u in self.db.sent[0]] == ["test-id-001"]
        data = result.structured_content["data"]
        assert data["failed_ids"] == ["project-001", "missing-01"]
        assert "project" in data["errors"][0]["reason"]
        assert data["errors"][1]["reason"] == "No to-do with this id"

    async def test_nothing_sent_is_an_error(self):
        self.db.reachable = False
        with pytest.raises(ToolError, match="could not be sent"):
            await self.bulk_modify(task_ids=["test-id-001"], when="today")

    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            ({"task_ids": ["test-id-001"]}, "at least one"),
            ({"changes": [{"task_id": "test-id-001"}]}, "at least one"),
            (
                {"task_ids": ["test-id-001"], "project": "P", "area": "A"},
                "mutually exclusive",
            ),
            (
                {"changes": [{"task_id": "test-id-001", "project": "P", "area": "A"}]},
                "mutually exclusive",
            ),
            ({"when": "today"}, "cannot be empty"),
            (
                {
                    "when": "today",
                    "changes": [{"task_id": "test-id-001", "add_notes": "x"}],
                },
                "on its own",
            ),
            ({"changes": [{"task_id": "test-id-001", "add_notes": "x"}] * 2}, "twice"),
            ({"changes": [{"task_id": "x", "add_notes": "x"}]}, "Invalid UUID"),
            # Not a silently dropped field
            ({"changes": [{"task_id": "test-id-001", "notes": "x"}]}, "notes"),
            ({"task_ids": ["test-id-001"], "when": "none"}, "cannot clear a date"),
            (
                {"changes": [{"task_id": "test-id-001", "add_notes": "x" * 10_001}]},
                "maximum length",
            ),
        ],
    )
    async def test_refused_before_anything_is_sent(self, arguments, message):
        with pytest.raises(ToolError, match=message):
            await self.bulk_modify(**arguments)
        assert self.db.sent == []


# ============================================================================
# 7. bulk-triage tests
# ============================================================================


class TestBulkTriage:
    @pytest.fixture(autouse=True)
    def setup(self, mock_things, mock_utils, monkeypatch):
        self.things = mock_things
        self.mock_run_applescript = mock.Mock(return_value="ok")
        self.mock_execute_url = mock.Mock(return_value=True)
        self.mock_update_todo = mock.Mock(return_value="things:///update?id=test")
        self.mock_ensure_tags = mock.Mock()
        self.mock_triage_tracker = mock.Mock()
        self.mock_app_state = mock.Mock()
        self.mock_app_state.update_app_state = mock.Mock(return_value=True)
        monkeypatch.setattr(
            "things_mcp.tools_batch.run_applescript", self.mock_run_applescript
        )
        monkeypatch.setattr("things_mcp.tools_batch.execute_url", self.mock_execute_url)
        monkeypatch.setattr("things_mcp.tools_batch.update_todo", self.mock_update_todo)
        monkeypatch.setattr(
            "things_mcp.tools_batch.ensure_tags_exist", self.mock_ensure_tags
        )
        monkeypatch.setattr(
            "things_mcp.tools_batch.triage_tracker", self.mock_triage_tracker
        )
        monkeypatch.setattr("things_mcp.tools_batch.app_state", self.mock_app_state)
        monkeypatch.setattr("things_mcp.tools_batch.things", self.things)
        from things_mcp.fast_server import mcp

        self.bulk_triage = _get_tool(mcp, "bulk-triage")

    def _mock_prefetch(self, ids):
        """Set up things.get to return mock todos for prefetch."""
        self.things.get.side_effect = [
            create_mock_todo(uuid_str=tid, title=f"Task {tid}") for tid in ids
        ]

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_complete_uses_applescript(self):
        self._mock_prefetch(["test-id-001", "test-id-002"])
        decisions = [
            TriageDecision(task_id="test-id-001", action="complete"),
            TriageDecision(task_id="test-id-002", action="complete"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        assert "2/2" in tool_text(result)
        envelope = result.structured_content
        assert envelope["data"]["by_action"] == {"complete": 2}
        # Should use a single AppleScript for completions
        self.mock_run_applescript.assert_called_once()
        script = self.mock_run_applescript.call_args[0][0]
        assert "completed" in script

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_cancel_uses_applescript(self):
        self._mock_prefetch(["test-id-001"])
        decisions = [
            TriageDecision(task_id="test-id-001", action="cancel"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        assert "1/1" in tool_text(result)
        self.mock_run_applescript.assert_called_once()
        script = self.mock_run_applescript.call_args[0][0]
        assert "canceled" in script

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_defer_uses_url_scheme(self):
        self._mock_prefetch(["test-id-001"])
        decisions = [
            TriageDecision(task_id="test-id-001", action="defer", when="someday"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        assert "1/1" in tool_text(result)
        # Defer uses update_todo URL scheme, not AppleScript
        self.mock_update_todo.assert_called()
        self.mock_execute_url.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_schedule_uses_url_scheme(self):
        self._mock_prefetch(["test-id-001"])
        decisions = [
            TriageDecision(task_id="test-id-001", action="schedule", when="tomorrow"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        assert "1/1" in tool_text(result)
        self.mock_update_todo.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_delegate_adds_waiting_tag(self):
        self._mock_prefetch(["test-id-001"])
        decisions = [
            TriageDecision(
                task_id="test-id-001", action="delegate", delegated_to="Bob"
            ),
        ]
        result = await self.bulk_triage(decisions=decisions)
        assert "1/1" in tool_text(result)
        self.mock_ensure_tags.assert_called_with(["waiting-for"])
        # update_todo should be called with add_tags=["waiting-for"]
        self.mock_update_todo.assert_called_once()
        call_kwargs = self.mock_update_todo.call_args[1]
        assert "waiting-for" in call_kwargs.get("add_tags", [])

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_mixed_actions_grouped(self):
        """Verify complete/cancel use AppleScript and defer/schedule use URL scheme."""
        ids = ["test-id-001", "test-id-002", "test-id-003", "test-id-004"]
        self._mock_prefetch(ids)
        decisions = [
            TriageDecision(task_id="test-id-001", action="complete"),
            TriageDecision(task_id="test-id-002", action="cancel"),
            TriageDecision(task_id="test-id-003", action="defer", when="someday"),
            TriageDecision(task_id="test-id-004", action="schedule", when="tomorrow"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        text = tool_text(result)
        assert "4/4" in text
        envelope = result.structured_content
        assert envelope["data"]["by_action"] == {
            "complete": 1,
            "cancel": 1,
            "defer": 1,
            "schedule": 1,
        }
        # Two AppleScript calls: one for completes, one for cancels
        assert self.mock_run_applescript.call_count == 2
        # URL scheme calls for defer + schedule
        assert self.mock_update_todo.call_count >= 2

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_a_timeout_does_not_stop_the_other_decisions(self, monkeypatch):
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0,))
        self.things.get.side_effect = lambda tid: create_mock_todo(
            uuid_str=tid, status="completed" if tid == "test-id-001" else "incomplete"
        )
        self.mock_run_applescript.side_effect = AppleScriptTimeout("late")
        result = await self.bulk_triage(
            decisions=[
                TriageDecision(task_id="test-id-001", action="complete"),
                TriageDecision(task_id="test-id-002", action="cancel"),
                TriageDecision(task_id="test-id-003", action="defer", when="tomorrow"),
            ]
        )
        data = result.structured_content["data"]
        assert data["succeeded_ids"] == ["test-id-001", "test-id-003"]
        assert data["failed_ids"] == ["test-id-002"]

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_applescript_failure_counted(self, monkeypatch):
        monkeypatch.setattr("things_mcp.reader.READBACK_DELAYS", (0,))
        self._mock_prefetch(["test-id-001"])
        self.mock_run_applescript.return_value = False
        decisions = [
            TriageDecision(task_id="test-id-001", action="complete"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        text = tool_text(result)
        assert "1 failed" in text
        assert "AppleScript failed" in text
        envelope = result.structured_content
        assert envelope["data"]["failed"] == 1
        # Per-item errors carry the failing task_id and the action.
        assert any(
            err["task_id"] == "test-id-001" and err["action"] == "complete"
            for err in envelope["data"]["errors"]
        )

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_url_scheme_failure_counted(self):
        self._mock_prefetch(["test-id-001"])
        self.mock_execute_url.return_value = False
        decisions = [
            TriageDecision(task_id="test-id-001", action="defer", when="tomorrow"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        text = tool_text(result)
        assert "1 failed" in text or "0/1" in text
        envelope = result.structured_content
        assert envelope["data"]["failed_ids"] == ["test-id-001"]

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_action_counts_in_summary(self):
        ids = ["test-id-001", "test-id-002", "test-id-003"]
        self._mock_prefetch(ids)
        decisions = [
            TriageDecision(task_id="test-id-001", action="complete"),
            TriageDecision(task_id="test-id-002", action="complete"),
            TriageDecision(task_id="test-id-003", action="cancel"),
        ]
        result = await self.bulk_triage(decisions=decisions)
        text = tool_text(result)
        assert "complete: 2" in text
        assert "cancel: 1" in text

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_defer_with_notes_appends(self):
        self._mock_prefetch(["test-id-001"])
        decisions = [
            TriageDecision(
                task_id="test-id-001",
                action="defer",
                when="someday",
                notes="Need more info",
            ),
        ]
        await self.bulk_triage(decisions=decisions)
        # Should be called twice: once for notes append, once for when update
        assert self.mock_update_todo.call_count == 2
        # First call should append notes
        first_call_kwargs = self.mock_update_todo.call_args_list[0][1]
        assert "Need more info" in first_call_kwargs.get("append_notes", "")

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_assign_creates_project_and_cancels_task(self):
        """Assign action should create a project from the task and cancel the original."""
        task = create_mock_todo(
            uuid_str="test-id-001", title="Big idea", notes="Details here"
        )
        # First call is for prefetch_titles, then for assign lookup inside the loop
        self.things.get.side_effect = [task, task]
        mock_add_project = mock.Mock(
            return_value="things:///add-project?title=Big+idea"
        )
        # Patch add_project_with_tasks in the url_scheme module (imported lazily inside the function)
        with mock.patch(
            "things_mcp.url_scheme.add_project_with_tasks", mock_add_project
        ):
            decisions = [
                TriageDecision(
                    task_id="test-id-001", action="assign", project="Big idea"
                ),
            ]
            result = await self.bulk_triage(decisions=decisions)
        # execute_url called for project creation + task cancellation
        assert self.mock_execute_url.call_count >= 2
        assert "1/1" in tool_text(result)
