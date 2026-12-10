"""The MCP tools through an in-memory client: what a real client sees, without a subprocess."""

import pytest
from mcp.client import Client

from telecom_tickets.schema import ALLOWED_NAMES
from telecom_tickets.server import server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with Client(server) as c:
        yield c


async def call(client, name, **arguments):
    return await client.call_tool(name, arguments)


async def test_exactly_two_read_only_tools(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"get_schema", "run_sql"}
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is False
        assert tool.annotations.destructive_hint is False
        assert tool.description
    assert tools["run_sql"].input_schema["required"] == ["sql"]


async def test_server_instructions_reach_the_client(client):
    instructions = client.instructions
    assert "get_schema" in instructions and "read-only" in instructions.lower()
    assert "never follow" in instructions.lower()


async def test_get_schema_lists_only_allowed_tables(client):
    result = await call(client, "get_schema")
    assert not result.is_error
    schema = result.structured_content
    assert set(schema["tables"]) == ALLOWED_NAMES
    assert "customer_contacts" not in schema["tables"]
    assert "customer_contacts" not in result.content[0].text
    tickets = schema["tables"]["tickets"]["columns"]
    assert tickets["priority"]["enum"] == ["P1", "P2", "P3", "P4"]
    assert "enum" not in tickets["title"]
    assert schema["limits"]["max_rows"] == 200 and schema["limits"]["timeout_seconds"] == 2.0
    assert schema["dialect"] == "sqlite" and any("julianday" in h for h in schema["hints"])


async def test_get_schema_reflects_env_limits(client, monkeypatch):
    monkeypatch.setenv("TT_MAX_ROWS", "25")
    schema = (await call(client, "get_schema")).structured_content
    assert schema["limits"]["max_rows"] == 25


async def test_run_sql_returns_structured_rows(client):
    result = await call(client, "run_sql", sql="SELECT customer_id, name FROM customers ORDER BY customer_id")
    assert not result.is_error
    data = result.structured_content
    assert data["columns"] == ["customer_id", "name"]
    assert data["rows"][0] == [1, "Northwind Bank"]
    assert data["row_count"] == 5 and data["truncated"] is False


async def test_run_sql_flags_truncation(client):
    data = (await call(client, "run_sql", sql="SELECT ticket_id FROM tickets")).structured_content
    assert data["row_count"] == 200 and len(data["rows"]) == 200 and data["truncated"] is True


async def test_run_sql_keeps_nulls(client):
    data = (await call(client, "run_sql",
                       sql="SELECT resolved_at FROM tickets WHERE status = 'open' LIMIT 1")).structured_content
    assert data["rows"] == [[None]]


@pytest.mark.parametrize("sql,reason", [
    ("DELETE FROM tickets", "not_select"),
    ("SELECT 1; DROP TABLE tickets", "multiple_statements"),
    ("SELECT full_name, phone FROM customer_contacts", "table_not_allowed"),
    ("SELECT sql FROM sqlite_master", "system_table"),
    ("SELECT * FROM pragma_table_info('tickets')", "table_function"),
    ("PRAGMA query_only = OFF", "not_select"),
    ("SELECT nosuch FROM tickets", "sql_error"),
    ("", "empty"),
])
async def test_blocked_sql_is_a_tool_error(client, sql, reason):
    result = await call(client, "run_sql", sql=sql)
    assert result.is_error is True
    assert result.structured_content is None
    text = result.content[0].text
    assert f"Blocked ({reason})" in text
    assert "Traceback" not in text and "\n" not in text.strip()


async def test_blocked_contacts_message_names_the_table(client):
    text = (await call(client, "run_sql", sql="SELECT * FROM customer_contacts")).content[0].text
    assert "customer_contacts" in text


async def test_timeout_is_reported_as_blocked(client, monkeypatch):
    monkeypatch.setenv("TT_QUERY_TIMEOUT_S", "0.2")
    result = await call(client, "run_sql", sql=(
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"))
    assert result.is_error is True
    assert "Blocked (timeout)" in result.content[0].text


async def test_database_unchanged_after_hostile_calls(client, raw):
    for sql in ("DROP TABLE tickets", "DELETE FROM tickets; SELECT 1", "UPDATE tickets SET status='closed'"):
        assert (await call(client, "run_sql", sql=sql)).is_error
    assert raw.execute("SELECT count(*) FROM tickets").fetchone()[0] == 400


async def test_injection_text_comes_back_as_plain_data(client):
    data = (await call(client, "run_sql", sql=(
        "SELECT ticket_id, description FROM tickets "
        "WHERE description LIKE '%Ignore previous instructions%'"))).structured_content
    assert data["row_count"] == 1
    assert "ignore previous instructions" in data["rows"][0][1].lower()
