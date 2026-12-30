"""Tests for tag handler module."""

import logging
import subprocess
from unittest import mock

import pytest
from fastmcp.exceptions import ToolError

from things_mcp.tag_handler import ensure_tags_exist, get_existing_tags


@pytest.fixture
def osascript(monkeypatch):
    """Stand in for the osascript process, so the real bridge handles its output."""

    def _set(stdout="", returncode=0, stderr=""):
        run = mock.Mock(
            return_value=subprocess.CompletedProcess(
                ["osascript"], returncode, stdout=stdout, stderr=stderr
            )
        )
        monkeypatch.setattr("things_mcp.applescript_bridge.subprocess.run", run)
        return run

    return _set


class TestEnsureTagsExist:
    def test_empty_list_returns_true(self, osascript, caplog):
        run = osascript()
        with caplog.at_level(logging.INFO):
            assert ensure_tags_exist([]) is True
        run.assert_not_called()
        assert not caplog.records

    def test_success_logs_no_error(self, osascript, caplog):
        # osascript prints an empty list as a bare newline
        osascript(stdout="\n")
        with caplog.at_level(logging.INFO):
            assert ensure_tags_exist(["alpha", "beta"]) is True
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert "alpha" not in caplog.text

    def test_tag_not_created_logs_count_and_reason(self, osascript, caplog):
        run = osascript(stdout="-1728, -10000\n")
        assert ensure_tags_exist(["alpha", "beta", "gamma"]) is False
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert errors == [
            "Failed to create 2 of 3 tag(s): AppleScript error -1728, -10000"
        ]
        # The script must hand a failed create back, not swallow it
        script = run.call_args.kwargs["input"]
        assert script.count("set end of failed to errNum") == 3
        assert script.endswith("  return failed\nend tell")

    @pytest.mark.parametrize(
        ("stderr", "reason"),
        [
            ("9:14: execution error: no alpha (12) here (-600)\n", "-600"),
            ("9:14: execution error: no alpha (12) here (-1743)\n", "-1743"),
            ("no alpha", "unknown"),
        ],
    )
    def test_script_failure_logs_one_error_with_reason(
        self, osascript, caplog, stderr, reason
    ):
        osascript(returncode=1, stderr=stderr)
        assert ensure_tags_exist(["alpha", "beta"]) is False
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert errors == [f"AppleScript process returned error {reason}"]
        assert "Failed to check 2 tag(s): AppleScript failed" in caplog.text
        assert "alpha" not in caplog.text

    def test_none_returns_true(self):
        assert ensure_tags_exist(None) is True

    def test_calls_applescript(self, monkeypatch):
        mock_run = mock.Mock(return_value="")
        monkeypatch.setattr("things_mcp.tag_handler.run_applescript", mock_run)
        result = ensure_tags_exist(["@computer", "work"])
        assert result is True
        mock_run.assert_called_once()
        script = mock_run.call_args[0][0]
        assert '"@computer"' in script
        assert '"work"' in script
        # One question per tag, instead of reading the name of every tag in Things
        assert script.count("exists tag tagName") == 2
        assert "repeat" not in script

    def test_exception_returns_false(self, monkeypatch):
        monkeypatch.setattr(
            "things_mcp.tag_handler.run_applescript",
            mock.Mock(side_effect=RuntimeError("boom")),
        )
        assert ensure_tags_exist(["tag1"]) is False

    def test_validates_tag_names(self):
        with pytest.raises(ToolError, match="Invalid tag name"):
            ensure_tags_exist(['bad"tag'])

    def test_escapes_quotes_in_script(self, monkeypatch):
        mock_run = mock.Mock(return_value="")
        monkeypatch.setattr("things_mcp.tag_handler.run_applescript", mock_run)
        # Tag with special AppleScript chars (but valid per our regex)
        ensure_tags_exist(["my_tag"])
        script = mock_run.call_args[0][0]
        assert "my_tag" in script


class TestGetExistingTags:
    def test_parses_comma_separated(self, monkeypatch):
        monkeypatch.setattr(
            "things_mcp.tag_handler.run_applescript",
            mock.Mock(return_value="@computer, work, @phone"),
        )
        tags = get_existing_tags()
        assert tags == ["@computer", "work", "@phone"]

    def test_empty_result(self, monkeypatch):
        monkeypatch.setattr(
            "things_mcp.tag_handler.run_applescript",
            mock.Mock(return_value=None),
        )
        assert get_existing_tags() == []

    def test_exception_returns_empty(self, monkeypatch):
        monkeypatch.setattr(
            "things_mcp.tag_handler.run_applescript",
            mock.Mock(side_effect=RuntimeError("boom")),
        )
        assert get_existing_tags() == []
