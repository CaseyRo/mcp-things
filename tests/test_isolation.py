"""The default run must not reach the live Things app, its database or state folder."""

import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from tests.conftest import pytest_runtest_setup
from things_mcp import auth, config, logging_config, repeat, triage_tracker, utils
from things_mcp.settings import Settings
from things_mcp.sqlite_reader import _detect_db_path
from things_mcp.url_scheme import execute_url

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "start",
    [
        lambda: subprocess.run(["osascript", "-e", "return 1"]),
        lambda: subprocess.run(["/usr/bin/open", "-g", "things:///show"]),
        lambda: os.popen("osascript", "w"),  # what webbrowser.open does on macOS
    ],
)
def test_osascript_and_open_fail_the_test(start):
    with pytest.raises(pytest.fail.Exception, match="live Things app"):
        start()


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS starts osascript")
def test_the_guard_gets_past_the_broad_excepts_in_src():
    with pytest.raises(pytest.fail.Exception, match="osascript"):
        execute_url("things:///show?id=today")


def test_an_isolated_run_skips_real_tests():
    real_item = mock.Mock(**{"get_closest_marker.return_value": pytest.mark.real.mark})
    with pytest.raises(pytest.skip.Exception, match="-m real"):
        pytest_runtest_setup(real_item)


def test_child_processes_find_the_stand_ins():
    result = subprocess.run(
        ["/bin/sh", "-c", "command -v osascript; command -v open"],
        text=True,
        capture_output=True,
    )
    assert [Path(p).parent for p in result.stdout.split()] == [Path.home() / "bin"] * 2


def test_state_env_file_and_database_are_not_the_live_ones():
    home = Path.home()
    paths = [
        auth._find_env_file(),
        config._find_env_file(),
        config.CONFIG_FILE,
        logging_config.LOGS_DIR,
        repeat.STATE_FILE,
        triage_tracker.HISTORY_FILE,
        Path(utils.dead_letter_queue.dlq_file),
        *(
            Path(h.baseFilename)
            for h in logging.getLogger().handlers
            if isinstance(h, logging.FileHandler) and h.baseFilename != os.devnull
        ),
    ]
    assert home.name.startswith("mcp-things-tests-")
    for path in paths:
        assert path.resolve().is_relative_to(home.resolve()), path
    assert Settings.model_config["env_file"] is None
    assert _detect_db_path() is None
