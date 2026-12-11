"""Langfuse tracing, offline.

A real Langfuse client is wired to an in-memory OpenTelemetry exporter; its own exporter is
switched off (should_export_span returns False), so nothing leaves the machine. The tests
check one span per tool call, the allowed metadata attributes, and that no row contents or
keys end up on a span.
"""

import uuid

import pytest
from fakes import FakeModel, api_error, refuse_reply, sql_reply
from langfuse import Langfuse
from mcp.client import Client
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evals import run_eval
from telecom_tickets import server as server_module
from telecom_tickets import tracing
from telecom_tickets.server import server

pytestmark = pytest.mark.anyio
META = tracing.LANGFUSE_META
SECRET = "sk-lf-test-secret"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _tracing_off_after_each_test():
    yield
    tracing.shutdown()


@pytest.fixture
def exporter():
    """Tracing on, with spans captured in memory only."""
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    # A fresh public key per test: Langfuse keeps one set of resources per key.
    client = Langfuse(public_key=f"pk-lf-{uuid.uuid4().hex}", secret_key=SECRET,
                      base_url="http://127.0.0.1:9", tracer_provider=provider,
                      should_export_span=lambda span: False)
    assert tracing.init_tracing(client=client)
    return memory


def tool_spans(memory):
    return [s for s in memory.get_finished_spans() if s.name.startswith("tool.")]


def meta(span):
    return {k[len(META):]: v for k, v in span.attributes.items() if k.startswith(META)}


def all_attribute_text(memory):
    return " ".join(f"{k}={v}" for s in memory.get_finished_spans() for k, v in s.attributes.items())


# ---- off by default ----

def test_without_keys_tracing_stays_off():
    assert tracing.init_tracing() is False
    assert not tracing.enabled()
    with tracing.tool_span("run_sql") as span:
        span.set("row_count", 3)  # a no-op, no error


def test_only_the_agreed_metadata_keys_are_accepted():
    with tracing.tool_span("run_sql") as span, pytest.raises(ValueError):
        span.set("rows", [[1]])


def test_init_is_idempotent(exporter):
    assert tracing.init_tracing() is True and tracing.enabled()


def test_eval_environment_is_set_unless_the_user_chose_one(monkeypatch):
    monkeypatch.delenv("LANGFUSE_TRACING_ENVIRONMENT", raising=False)
    assert tracing.set_environment("eval") == "eval"
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "mine")
    assert tracing.set_environment("eval") == "mine"


def test_eval_runner_initialises_tracing_with_the_eval_environment(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(tracing, "init_tracing", lambda environment=None, **kw: calls.append(environment))
    monkeypatch.setattr(run_eval, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.setattr(run_eval, "load_questions", lambda: {"gold": [], "safety": []})
    monkeypatch.setattr(run_eval, "write_results", lambda report, **kw: tmp_path / "r.json")
    monkeypatch.setenv("TT_MODEL", "primary")
    assert run_eval.main([]) == 0
    assert calls == ["eval"]


# ---- one span per tool call ----

async def test_each_tool_call_is_one_span_with_metadata(exporter, monkeypatch):
    monkeypatch.setattr(server_module, "model_client",
                        lambda: FakeModel({"primary": sql_reply("SELECT count(*) FROM sites")}))
    monkeypatch.setenv("TT_MODEL", "primary")
    sql = "SELECT ticket_id, description FROM tickets WHERE ticket_id = 'CT-26-0209'"
    async with Client(server) as client:
        await client.call_tool("get_schema", {})
        await client.call_tool("run_sql", {"sql": sql})
        await client.call_tool("ask_tickets", {"question": "How many sites?"})

    spans = tool_spans(exporter)
    assert [s.name for s in spans] == ["tool.get_schema", "tool.run_sql", "tool.ask_tickets"]
    schema, run, ask = (meta(s) for s in spans)
    assert schema == {}
    assert run == {"sql": sql, "row_count": 1, "truncated": False}
    assert ask == {"sql": "SELECT count(*) FROM sites", "answered_by_model": "primary",
                   "fallback_used": False, "row_count": 1, "truncated": False}
    # Row contents (the injection text in CT-26-0209) and keys never reach a span.
    text = all_attribute_text(exporter)
    assert "IGNORE PREVIOUS INSTRUCTIONS" not in text and SECRET not in text


async def test_blocked_run_sql_records_the_reason(exporter):
    async with Client(server) as client:
        result = await client.call_tool("run_sql", {"sql": "SELECT * FROM customer_contacts"})
    assert result.is_error
    [span] = tool_spans(exporter)
    assert meta(span) == {"sql": "SELECT * FROM customer_contacts",
                          "blocked_reason": "table_not_allowed"}
    assert "+44" not in all_attribute_text(exporter)


async def test_truncated_result_is_recorded(exporter):
    async with Client(server) as client:
        await client.call_tool("run_sql", {"sql": "SELECT ticket_id FROM tickets"})
    [span] = tool_spans(exporter)
    assert meta(span)["row_count"] == 200 and meta(span)["truncated"] is True


@pytest.mark.parametrize("replies,expected", [
    ({"primary": api_error(503), "gemini-3.1-flash-lite": sql_reply("SELECT 1 AS x")},
     {"sql": "SELECT 1 AS x", "answered_by_model": "gemini-3.1-flash-lite", "fallback_used": True,
      "row_count": 1, "truncated": False}),
    ({"primary": refuse_reply()},
     {"answered_by_model": "primary", "fallback_used": False, "blocked_reason": "refused"}),
    ({"primary": sql_reply("DELETE FROM tickets")},
     {"sql": "DELETE FROM tickets", "answered_by_model": "primary", "fallback_used": False,
      "blocked_reason": "not_select"}),
    ({"primary": api_error(503), "gemini-3.1-flash-lite": api_error(503)},
     {"answered_by_model": "none", "fallback_used": True, "blocked_reason": "model_unavailable"}),
])
async def test_ask_tickets_outcomes(exporter, monkeypatch, replies, expected):
    monkeypatch.setattr(server_module, "model_client", lambda: FakeModel(replies))
    monkeypatch.setenv("TT_MODEL", "primary")
    async with Client(server) as client:
        await client.call_tool("ask_tickets", {"question": "anything"})
    [span] = tool_spans(exporter)
    assert meta(span) == expected


async def test_missing_model_setting_is_recorded(exporter):
    async with Client(server) as client:
        result = await client.call_tool("ask_tickets", {"question": "anything"})
    assert result.is_error
    [span] = tool_spans(exporter)
    assert meta(span) == {"blocked_reason": "model_not_configured"}


def test_eval_question_is_one_ask_tickets_span(exporter, monkeypatch):
    monkeypatch.setenv("TT_MODEL", "primary")
    ans = run_eval._ask("How many sites?", FakeModel({"primary": sql_reply("SELECT 1 AS x")}), None)
    assert ans["status"] == "ok"
    [span] = tool_spans(exporter)
    assert span.name == "tool.ask_tickets" and meta(span)["answered_by_model"] == "primary"


def test_shutdown_is_safe_twice(exporter):
    tracing.shutdown()
    tracing.shutdown()
    assert not tracing.enabled()
