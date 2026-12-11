"""The MCP tools through an in-memory client: what a real client sees, without a subprocess."""

import pytest
from fakes import FakeModel, api_error, refuse_reply, sql_reply
from mcp.client import Client

from telecom_tickets import server as server_module
from telecom_tickets.schema import ALLOWED_NAMES
from telecom_tickets.server import server
from telecom_tickets.text_to_sql import FRIENDLY_MESSAGE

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


async def test_exactly_three_read_only_tools(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"get_schema", "run_sql", "ask_tickets"}
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is False
        assert tool.annotations.destructive_hint is False
        assert tool.description
    assert tools["run_sql"].input_schema["required"] == ["sql"]
    assert tools["ask_tickets"].input_schema["required"] == ["question"]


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


# --- ask_tickets, with a fake model ---------------------------------------------------------

@pytest.fixture
def fake_model(monkeypatch):
    """Install a FakeModel behind ask_tickets. Call it with the replies."""
    monkeypatch.setenv("TT_MODEL", "primary-model")
    monkeypatch.setenv("TT_FALLBACK_MODEL", "fallback-model")

    def install(replies):
        model = FakeModel(replies)
        monkeypatch.setattr(server_module, "model_client", lambda: model)
        return model
    return install


async def test_ask_tickets_returns_sql_and_rows(client, fake_model):
    fake_model({"primary-model": sql_reply("SELECT count(*) AS n FROM tickets WHERE priority = 'P1'")})
    result = await call(client, "ask_tickets", question="How many P1 tickets?")
    assert not result.is_error
    data = result.structured_content
    assert data["status"] == "ok" and data["model"] == "primary-model" and data["fallback_used"] is False
    assert data["sql"].startswith("SELECT count(*)") and data["columns"] == ["n"]
    assert data["rows"][0][0] > 0 and data["truncated"] is False


async def test_ask_tickets_blocked_sql_is_a_tool_error(client, fake_model, raw):
    fake_model({"primary-model": sql_reply("SELECT full_name,\n  phone FROM customer_contacts")})
    result = await call(client, "ask_tickets", question="Contacts?")
    assert result.is_error is True
    text = result.content[0].text
    assert "Blocked (table_not_allowed)" in text and "Generated SQL: SELECT full_name, phone" in text
    assert "\n" not in text.strip() and "Traceback" not in text


async def test_ask_tickets_refusal_is_a_normal_result(client, fake_model):
    fake_model({"primary-model": refuse_reply("Contact details are not available.")})
    result = await call(client, "ask_tickets", question="Phone numbers of contacts")
    assert not result.is_error
    data = result.structured_content
    assert data["status"] == "refused" and data["message"] == "Contact details are not available."
    assert data["rows"] == [] and data["sql"] is None


async def test_ask_tickets_falls_back(client, fake_model):
    model = fake_model({"primary-model": api_error(503), "fallback-model": sql_reply("SELECT 1 AS one")})
    data = (await call(client, "ask_tickets", question="q")).structured_content
    assert data["model"] == "fallback-model" and data["fallback_used"] is True and data["rows"] == [[1]]
    assert [m for m, _ in model.calls] == ["primary-model", "fallback-model"]


async def test_ask_tickets_both_fail_gives_friendly_text(client, fake_model):
    fake_model({"primary-model": api_error(503), "fallback-model": api_error(429, "RESOURCE_EXHAUSTED")})
    result = await call(client, "ask_tickets", question="q")
    text = result.content[0].text
    assert result.is_error is True and FRIENDLY_MESSAGE in text
    assert "503" not in text and "429" not in text and "{" not in text


async def test_ask_tickets_non_transient_error_is_not_hidden(client, fake_model):
    model = fake_model({"primary-model": api_error(400, "INVALID_ARGUMENT"), "fallback-model": sql_reply("SELECT 1")})
    result = await call(client, "ask_tickets", question="q")
    assert result.is_error is True and FRIENDLY_MESSAGE not in result.content[0].text
    assert [m for m, _ in model.calls] == ["primary-model"]


async def test_ask_tickets_invalid_reply(client, fake_model):
    fake_model({"primary-model": "not json"})
    result = await call(client, "ask_tickets", question="q")
    assert result.is_error is True and "invalid_reply" in result.content[0].text


async def test_ask_tickets_without_model_name(client, fake_model, monkeypatch):
    fake_model({})
    monkeypatch.delenv("TT_MODEL")
    result = await call(client, "ask_tickets", question="q")
    assert result.is_error is True and "TT_MODEL is not set" in result.content[0].text


# --- .env loading ---------------------------------------------------------------------------

def test_load_env_reads_file_without_overriding(tmp_path, monkeypatch, caplog):
    env = tmp_path / ".env"
    env.write_text("TT_MODEL=from-file\nTT_FALLBACK_MODEL=fb-from-file\nGOOGLE_API_KEY=secret-value-123\n")
    monkeypatch.setattr(server_module, "ENV_FILE", env)
    monkeypatch.setenv("TT_FALLBACK_MODEL", "already-set")
    with caplog.at_level("DEBUG"):
        server_module.load_env()
    import os
    assert os.environ["TT_MODEL"] == "from-file"
    assert os.environ["TT_FALLBACK_MODEL"] == "already-set"
    assert "secret-value-123" not in caplog.text and "from-file" not in caplog.text


def test_load_env_without_file(tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "ENV_FILE", tmp_path / "nope.env")
    server_module.load_env()  # no error
