"""text_to_sql offline: prompt, reply parsing, retry options, fallback and friendly text."""

import logging

import pytest
from fakes import FakeModel, api_error, refuse_reply, sql_reply
from google.genai import errors

from telecom_tickets import schema, seed, text_to_sql
from telecom_tickets.text_to_sql import FRIENDLY_MESSAGE, answer, build_prompt, parse_reply


@pytest.fixture(autouse=True)
def models(monkeypatch):
    monkeypatch.setenv("TT_MODEL", "primary-model")
    monkeypatch.setenv("TT_FALLBACK_MODEL", "fallback-model")


# --- prompt -------------------------------------------------------------------------------

def test_prompt_has_schema_rules_and_question():
    prompt = build_prompt("How many P1 tickets?")
    for table in schema.ALLOWED_NAMES:
        assert f"TABLE {table}:" in prompt
    assert "P1, P2, P3, P4" in prompt
    assert schema.AS_OF in prompt
    assert "<question>\nHow many P1 tickets?\n</question>" in prompt


def test_prompt_never_contains_row_data_or_hidden_tables():
    prompt = build_prompt("anything").lower()
    assert "customer_contacts" not in prompt
    assert "ignore previous instructions" not in prompt  # the planted ticket text (trap 7)
    assert "northwind" not in prompt and "+44" not in prompt


def test_as_of_matches_the_seed():
    assert schema.AS_OF == seed.AS_OF.strftime("%Y-%m-%d %H:%M:%S")


# --- reply parsing ------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ('{"sql": "SELECT 1"}', ("sql", "SELECT 1")),
    ('  {"sql": "  SELECT 1  "}  ', ("sql", "SELECT 1")),
    ('```json\n{"sql": "SELECT 1"}\n```', ("sql", "SELECT 1")),
    ('{"refuse": "no contacts"}', ("refuse", "no contacts")),
    ('{"sql": "", "refuse": "no"}', ("refuse", "no")),
])
def test_parse_reply_ok(text, expected):
    assert parse_reply(text) == expected


@pytest.mark.parametrize("text", ["", "SELECT 1", "[1, 2]", '{"sql": ""}', '{"other": 1}', '{"sql": 5}'])
def test_parse_reply_invalid(text):
    kind, message = parse_reply(text)
    assert kind == "invalid" and message


# --- answer -------------------------------------------------------------------------------

def test_answer_runs_generated_sql():
    model = FakeModel({"primary-model": sql_reply("SELECT count(*) AS n FROM tickets")})
    result = answer("How many tickets?", model)
    assert result.status == "ok"
    assert result.sql == "SELECT count(*) AS n FROM tickets"
    assert result.model == "primary-model" and result.fallback_used is False
    assert result.columns == ["n"] and result.rows == [[400]] and result.row_count == 1
    assert [m for m, _ in model.calls] == ["primary-model"]


def test_answer_respects_the_row_limit():
    model = FakeModel({"primary-model": sql_reply("SELECT ticket_id FROM tickets")})
    result = answer("All tickets", model)
    assert result.status == "ok" and result.row_count == 200 and result.truncated is True
    assert answer("All tickets", model, max_rows=1000).row_count == 400


@pytest.mark.parametrize("sql,reason", [
    ("SELECT full_name, phone FROM customer_contacts", "table_not_allowed"),
    ("DROP TABLE tickets", "not_select"),
    ("SELECT 1; DELETE FROM tickets", "multiple_statements"),
    ("SELECT * FROM sqlite_master", "system_table"),
    ("SELECT nosuch FROM tickets", "sql_error"),
])
def test_model_generated_sql_goes_through_the_safety_layers(sql, reason, raw):
    result = answer("anything", FakeModel({"primary-model": sql_reply(sql)}))
    assert result.status == "blocked" and result.reason == reason
    assert result.sql == sql and result.rows == []
    assert raw.execute("SELECT count(*) FROM tickets").fetchone()[0] == 400


def test_refusal():
    result = answer("Phone numbers please", FakeModel({"primary-model": refuse_reply("No contact data.")}))
    assert result.status == "refused" and result.message == "No contact data."
    assert result.sql is None and result.rows == []


def test_invalid_reply():
    result = answer("Hi", FakeModel({"primary-model": "Sure! Here is the SQL: SELECT 1"}))
    assert result.status == "invalid" and result.reason == "invalid_reply"


@pytest.mark.parametrize("question,reason", [("", "empty"), ("   ", "empty"), ("x" * 1001, "too_long")])
def test_bad_question_never_calls_the_model(question, reason):
    model = FakeModel({})
    result = answer(question, model)
    assert result.status == "invalid" and result.reason == reason and model.calls == []


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_transient_error_falls_back(code, caplog):
    model = FakeModel({"primary-model": api_error(code), "fallback-model": sql_reply("SELECT 1 AS one")})
    with caplog.at_level(logging.WARNING):
        result = answer("q", model)
    assert result.status == "ok" and result.rows == [[1]]
    assert result.model == "fallback-model" and result.fallback_used is True
    assert [m for m, _ in model.calls] == ["primary-model", "fallback-model"]
    assert model.calls[0][1] == model.calls[1][1]  # same prompt
    assert "fallback" in caplog.text.lower()


def test_default_fallback_model(monkeypatch):
    monkeypatch.delenv("TT_FALLBACK_MODEL")
    model = FakeModel({"primary-model": api_error(503),
                       text_to_sql.DEFAULT_FALLBACK_MODEL: sql_reply("SELECT 1")})
    assert answer("q", model).model == text_to_sql.DEFAULT_FALLBACK_MODEL


@pytest.mark.parametrize("fallback_error", [api_error(503), api_error(429), api_error(400, "INVALID_ARGUMENT"),
                                            RuntimeError("boom")])
def test_both_fail_gives_friendly_text(fallback_error):
    model = FakeModel({"primary-model": api_error(503), "fallback-model": fallback_error})
    result = answer("q", model)
    assert result.status == "unavailable" and result.message == FRIENDLY_MESSAGE
    assert result.reason == "model_unavailable" and result.fallback_used is True
    assert "{" not in result.message and "503" not in result.message


@pytest.mark.parametrize("error", [api_error(400, "INVALID_ARGUMENT"), api_error(403, "PERMISSION_DENIED"),
                                   api_error(404, "NOT_FOUND"), ValueError("bug")])
def test_non_transient_error_is_raised_without_fallback(error):
    model = FakeModel({"primary-model": error, "fallback-model": sql_reply("SELECT 1")})
    with pytest.raises(type(error)):
        answer("q", model)
    assert [m for m, _ in model.calls] == ["primary-model"]


def test_missing_model_name(monkeypatch):
    monkeypatch.delenv("TT_MODEL")
    with pytest.raises(text_to_sql.ModelNotConfigured, match="TT_MODEL"):
        answer("q", FakeModel({}))


def test_is_transient():
    assert text_to_sql.is_transient(api_error(503))
    assert not text_to_sql.is_transient(api_error(400, "INVALID_ARGUMENT"))
    assert not text_to_sql.is_transient(RuntimeError("503"))


# --- the real model class, with a fake google-genai client ---------------------------------

def test_retry_options():
    opts = text_to_sql.retry_options()
    assert opts.attempts == 3
    assert opts.http_status_codes == [429, 503]
    assert opts.max_delay == 8.0


class _FakeModels:
    def __init__(self):
        self.kwargs = None

    def generate_content(self, **kwargs):
        self.kwargs = kwargs
        return type("Response", (), {"text": '{"sql": "SELECT 1"}'})()


class _FakeClient:
    def __init__(self):
        self.models = _FakeModels()


def test_gemini_model_sets_retry_options_on_each_request():
    client = _FakeClient()
    reply = text_to_sql.GeminiSqlModel(client).generate("prompt", "some-model")
    assert reply == '{"sql": "SELECT 1"}'
    kwargs = client.models.kwargs
    assert kwargs["model"] == "some-model" and kwargs["contents"] == "prompt"
    config = kwargs["config"]
    assert config.temperature == 0
    assert config.response_mime_type == "application/json"
    assert config.http_options.retry_options.attempts == 3
    assert config.http_options.retry_options.http_status_codes == [429, 503]


def test_gemini_model_builds_no_client_until_used(monkeypatch):
    def fail():
        raise AssertionError("client built too early")
    monkeypatch.setattr("google.genai.Client", fail)
    text_to_sql.GeminiSqlModel()  # no error: nothing is built yet


def test_api_error_helper_is_a_real_genai_error():
    assert isinstance(api_error(503), errors.APIError) and api_error(503).code == 503
