"""Smoke tests for server startup.

These start the server the way `uv run server` does and check that it answers,
and that a server that does not is a failure and not a skip.
"""

import httpx
import pytest

from tests.conftest import TEST_API_KEY, running_server


@pytest.mark.integration
@pytest.mark.slow
class TestServerStartup:
    """Test that server starts correctly and endpoints respond."""

    def test_server_starts_and_mcp_needs_the_key(self):
        """The installed entry point serves /mcp, to clients with the key only."""
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

        with running_server("-m", "things_mcp.things_fast_server") as server:
            url = f"{server.base_url}/mcp"
            headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
            assert httpx.post(url, json=request).status_code == 401
            response = httpx.post(url, json=request, headers=headers)

        assert response.status_code == 200
        assert "get-tasks" in response.text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("code", "message"),
    [
        # More than a pipe holds, so a blocked child would end in a timeout.
        ("import sys; sys.exit('x' * 200_000 + 'boom')", "exited 1.*boom"),
        (
            "import sys, time; print('stuck', file=sys.stderr, flush=True); "
            "time.sleep(60)",
            "no answer in 2s.*stuck",
        ),
    ],
    ids=["dies", "silent"],
)
def test_a_server_that_is_not_there_fails_with_its_output(code, message):
    with pytest.raises(pytest.fail.Exception, match=f"(?s){message}"):
        with running_server("-c", code, timeout=2):
            pass
