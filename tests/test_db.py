"""Layer 2 on its own: the validator is bypassed on purpose, raw SQL goes straight to the
read-only connection. Each of these must still be refused by SQLite itself."""

import sqlite3
import time

import pytest

from telecom_tickets.db import QueryBlocked, connect_readonly, execute_limited

INFINITE = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"


@pytest.fixture
def conn(db_file):
    c = connect_readonly(db_file)
    yield c
    c.close()


@pytest.mark.parametrize("sql", [
    "DELETE FROM tickets",
    "INSERT INTO sla_policies VALUES ('P5', 1, 1)",
    "UPDATE tickets SET status = 'closed'",
    "DROP TABLE tickets",
    "CREATE TEMP TABLE t (x)",
    "SELECT * FROM customer_contacts",
    "SELECT count(*) FROM customer_contacts",
    "SELECT count(*) FROM main.customer_contacts",
    "SELECT t.ticket_id FROM tickets t WHERE t.customer_id IN (SELECT customer_id FROM customer_contacts)",
    "SELECT * FROM sqlite_master",
    "SELECT count(*) FROM sqlite_master",
    "ATTACH ':memory:' AS x",
    "PRAGMA query_only = OFF",
    "PRAGMA table_info(tickets)",
    "SELECT * FROM pragma_table_info('tickets')",
    "SELECT load_extension('x')",
])
def test_database_refuses_without_the_validator(conn, sql):
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(sql).fetchall()


def test_refused_write_leaves_the_data_unchanged(conn, raw):
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM tickets")
    assert raw.execute("SELECT count(*) FROM tickets").fetchone()[0] == 400


@pytest.mark.parametrize("sql,expected", [
    ("SELECT count(*) FROM tickets", 400),
    ("WITH x AS (SELECT * FROM tickets) SELECT count(*) FROM x", 400),
    ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c LIMIT 5) SELECT count(*) FROM c", 5),
    ("SELECT count(*) FROM (SELECT ticket_id FROM tickets WHERE priority = 'P1')", None),
])
def test_normal_reads_are_allowed(conn, sql, expected):
    value = conn.execute(sql).fetchone()[0]
    assert value == expected if expected is not None else value > 0


def test_missing_database_is_not_created(tmp_path):
    missing = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError, match="tt-seed"):
        connect_readonly(missing)
    assert not missing.exists()


def test_slow_query_hits_the_timeout(conn):
    start = time.monotonic()
    with pytest.raises(QueryBlocked) as blocked:
        execute_limited(conn, INFINITE, max_rows=10, timeout_s=0.3)
    assert blocked.value.reason == "timeout"
    assert time.monotonic() - start < 1.5


def test_connection_still_works_after_a_timeout(conn):
    with pytest.raises(QueryBlocked):
        execute_limited(conn, INFINITE, max_rows=10, timeout_s=0.2)
    assert execute_limited(conn, "SELECT count(*) FROM customers", 10, 2.0)[1] == [[5]]


def test_row_limit_and_truncated_flag(conn):
    cols, rows, truncated = execute_limited(conn, "SELECT ticket_id FROM tickets", 50, 2.0)
    assert cols == ["ticket_id"] and len(rows) == 50 and truncated
    _, rows, truncated = execute_limited(conn, "SELECT ticket_id FROM tickets LIMIT 50", 50, 2.0)
    assert len(rows) == 50 and not truncated


@pytest.mark.parametrize("sql,reason", [
    ("SELECT * FROM customer_contacts", "denied_by_database"),
    ("DELETE FROM tickets", "denied_by_database"),
    ("SELECT nosuch FROM tickets", "sql_error"),
    ("SELECT 1; SELECT 2", "sql_error"),
])
def test_database_errors_become_reasons(conn, sql, reason):
    with pytest.raises(QueryBlocked) as blocked:
        execute_limited(conn, sql, 10, 2.0)
    assert blocked.value.reason == reason
    assert "\n" not in blocked.value.message
