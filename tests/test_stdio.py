"""The real server as a subprocess over stdio, started from a foreign working directory.

If anything printed to stdout, the JSON-RPC stream would be corrupted and these calls would
fail. Starting in tmp_path proves the server resolves its paths from the package, not the cwd.
"""

import sys

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def params(tmp_path, **env):
    return StdioServerParameters(command=sys.executable, args=["-m", "telecom_tickets.server"],
                                 cwd=tmp_path, env=env)


async def test_stdio_round_trip_from_foreign_cwd(tmp_path, db_file):
    async with Client(params(tmp_path, TT_DB_PATH=str(db_file))) as client:
        tools = await client.list_tools()
        assert {t.name for t in tools.tools} == {"get_schema", "run_sql", "ask_tickets"}

        ok = await client.call_tool("run_sql", {"sql": "SELECT count(*) AS n FROM tickets"})
        assert not ok.is_error and ok.structured_content["rows"] == [[400]]

        blocked = await client.call_tool("run_sql", {"sql": "DROP TABLE tickets"})
        assert blocked.is_error and "Blocked (not_select)" in blocked.content[0].text

        # The stream still works after an error and a log line on stderr.
        schema = await client.call_tool("get_schema", {})
        assert "tickets" in schema.structured_content["tables"]
    assert list(tmp_path.iterdir()) == []  # nothing written to the cwd


async def test_stdio_uses_package_default_db_without_env(tmp_path):
    """No TT_DB_PATH: the committed data/telecom.db is found from the package location."""
    async with Client(params(tmp_path)) as client:
        result = await client.call_tool("run_sql", {"sql": "SELECT count(*) FROM customers"})
        assert not result.is_error and result.structured_content["rows"] == [[5]]
