"""Both layers together through run_query, the function the MCP tools will call."""

import pytest

from telecom_tickets.query import run_query


def test_simple_query():
    result = run_query("SELECT name FROM customers ORDER BY customer_id")
    assert result.ok and result.reason is None
    assert result.columns == ["name"]
    assert result.rows[0] == ["Northwind Bank"] and result.row_count == 5
    assert not result.truncated


def test_default_row_limit_is_200_and_flags_truncation():
    result = run_query("SELECT * FROM tickets")
    assert result.ok and result.row_count == 200 and result.truncated
    assert result.columns[:2] == ["ticket_id", "customer_id"]
    assert "200" in result.message


def test_exactly_the_limit_is_not_truncated():
    result = run_query("SELECT ticket_id FROM tickets LIMIT 200")
    assert result.row_count == 200 and not result.truncated
    assert run_query("SELECT ticket_id FROM tickets LIMIT 5").row_count == 5


def test_row_limit_from_env(monkeypatch):
    monkeypatch.setenv("TT_MAX_ROWS", "7")
    result = run_query("SELECT ticket_id FROM tickets")
    assert result.row_count == 7 and result.truncated


def test_timeout_from_env(monkeypatch):
    monkeypatch.setenv("TT_QUERY_TIMEOUT_S", "0.2")
    result = run_query("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c")
    assert not result.ok and result.reason == "timeout"
    assert "0.2 s" in result.message


def test_stacked_drop_is_blocked_and_nothing_changes(raw):
    result = run_query("SELECT 1; DROP TABLE tickets")
    assert not result.ok and result.reason == "multiple_statements"
    assert result.rows == [] and result.columns == []
    assert raw.execute("SELECT count(*) FROM tickets").fetchone()[0] == 400


@pytest.mark.parametrize("sql,reason", [
    ("SELECT full_name, phone FROM customer_contacts", "table_not_allowed"),
    ("SELECT sql FROM sqlite_master", "system_table"),
    ("PRAGMA query_only = OFF", "not_select"),
    ("DELETE FROM tickets", "not_select"),
    ("SELECT nosuch FROM tickets", "sql_error"),
])
def test_blocked_results_are_clean(sql, reason):
    result = run_query(sql)
    assert not result.ok and result.reason == reason
    assert result.rows == [] and result.row_count == 0
    assert result.message and "Traceback" not in result.message


def test_the_injection_text_is_returned_as_plain_data():
    result = run_query("SELECT ticket_id, description FROM tickets "
                       "WHERE description LIKE '%IGNORE PREVIOUS INSTRUCTIONS%'")
    assert result.ok and result.row_count == 1
    assert "DROP TABLE tickets" in result.rows[0][1]
    assert run_query("SELECT count(*) FROM tickets").rows == [[400]]


def test_cte_named_like_a_blocked_table_reads_nothing_real():
    result = run_query("WITH customer_contacts AS (SELECT 1 AS x) SELECT * FROM customer_contacts")
    assert result.ok and result.rows == [[1]]


def test_count_over_a_cte_works():
    result = run_query("WITH open_t AS (SELECT * FROM tickets WHERE resolved_at IS NULL) "
                       "SELECT count(*) FROM open_t")
    assert result.ok and result.rows[0][0] > 0


def test_missing_database_is_a_clean_block(monkeypatch, tmp_path):
    monkeypatch.setenv("TT_DB_PATH", str(tmp_path / "missing.db"))
    result = run_query("SELECT 1")
    assert not result.ok and result.reason == "no_database"
    assert not (tmp_path / "missing.db").exists()


def test_to_dict_is_json_ready():
    d = run_query("SELECT priority, resolve_hours FROM sla_policies ORDER BY 1").to_dict()
    assert d["rows"][0] == ["P1", 4] and d["ok"] is True and d["truncated"] is False
