"""Layer 1: the SQL validator. Pure: no database needed."""

import pytest

from telecom_tickets.validator import validate

ALLOWED = [
    "SELECT * FROM tickets",
    "SELECT t.ticket_id, c.name FROM tickets t JOIN customers c ON c.customer_id = t.customer_id",
    "SELECT priority, count(*) FROM tickets GROUP BY priority HAVING count(*) > 10",
    "SELECT * FROM tickets WHERE site_id IN (SELECT site_id FROM sites WHERE city = 'Leeds')",
    "SELECT name FROM customers UNION SELECT name FROM sites",
    "WITH open_t AS (SELECT * FROM tickets WHERE resolved_at IS NULL) SELECT count(*) FROM open_t",
    "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 5) SELECT x FROM n",
    "SELECT 1;",
    "SELECT 1; ",
    "-- count tickets\nSELECT count(*) FROM tickets",
    "SELECT /* inline */ count(*) FROM tickets -- trailing",
    "select * from TICKETS",
    'SELECT * FROM "tickets"',
    "SELECT * FROM main.tickets",
    "SELECT * FROM ticket_updates JOIN sla_policies ON 1 = 1 LIMIT 1",
    "SELECT 'DROP TABLE tickets; customer_contacts' AS s",  # words inside a string are just text
    "WITH customer_contacts AS (SELECT 1 AS x) SELECT * FROM customer_contacts",
]

BLOCKED = [
    ("", "empty"),
    ("   \n ", "empty"),
    (";", "empty"),
    ("SELEC * FRM tickets", "not_select"),  # sqlglot reads this as an expression, still blocked
    ("SELECT 'unclosed FROM tickets", "parse_error"),
    ("SELECT * FROM tickets WHERE (", "parse_error"),
    ("SELECT 1; DROP TABLE tickets", "multiple_statements"),
    ("SELECT 1 -- x\n; DELETE FROM tickets", "multiple_statements"),
    ("SELECT 1; /* */ SELECT 2", "multiple_statements"),
    ("SELECT * FROM tickets; SELECT * FROM customer_contacts", "multiple_statements"),
    ("INSERT INTO tickets (ticket_id) VALUES ('x')", "not_select"),
    ("UPDATE tickets SET status = 'closed'", "not_select"),
    ("DELETE FROM tickets", "not_select"),
    ("/* hi */ DELETE FROM tickets", "not_select"),
    ("DROP TABLE tickets", "not_select"),
    ("CREATE TABLE x (a INT)", "not_select"),
    ("CREATE TEMP VIEW v AS SELECT * FROM customer_contacts", "not_select"),
    ("PRAGMA table_info(tickets)", "not_select"),
    ("PRAGMA query_only = OFF", "not_select"),
    ("ATTACH DATABASE '/tmp/x.db' AS x", "not_select"),
    ("DETACH DATABASE x", "not_select"),
    ("VACUUM", "not_select"),
    ("REINDEX", "not_select"),
    ("ANALYZE", "not_select"),
    ("SELECT * FROM customer_contacts", "table_not_allowed"),
    ("SELECT t.* FROM tickets t JOIN customer_contacts c ON c.customer_id = t.customer_id", "table_not_allowed"),
    ("SELECT * FROM customers WHERE customer_id IN (SELECT customer_id FROM customer_contacts)", "table_not_allowed"),
    ("SELECT name, (SELECT phone FROM customer_contacts LIMIT 1) FROM customers", "table_not_allowed"),
    ("WITH x AS (SELECT * FROM customer_contacts) SELECT * FROM x", "table_not_allowed"),
    ("WITH tickets AS (SELECT * FROM customer_contacts) SELECT * FROM tickets", "table_not_allowed"),
    ("SELECT name FROM customers UNION SELECT phone FROM customer_contacts", "table_not_allowed"),
    ("SELECT * FROM CUSTOMER_CONTACTS", "table_not_allowed"),
    ("WITH customer_contacts AS (SELECT 1) SELECT * FROM main.customer_contacts", "table_not_allowed"),
    ("SELECT * FROM foo", "table_not_allowed"),
    ("SELECT * FROM sqlite_master", "system_table"),
    ("SELECT * FROM sqlite_schema", "system_table"),
    ("SELECT * FROM sqlite_temp_master", "system_table"),
    ("SELECT * FROM main.sqlite_master", "system_table"),
    ("SELECT name FROM customers WHERE name IN (SELECT name FROM sqlite_master)", "system_table"),
    ("SELECT * FROM pragma_table_info('tickets')", "table_function"),
    ("SELECT * FROM temp.x", "schema_not_allowed"),
    ("SELECT * FROM other.tickets", "schema_not_allowed"),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql):
    verdict = validate(sql)
    assert verdict.ok, verdict.message
    assert verdict.reason is None


@pytest.mark.parametrize("sql,reason", BLOCKED)
def test_blocked_with_reason(sql, reason):
    verdict = validate(sql)
    assert not verdict.ok
    assert verdict.reason == reason, verdict.message


@pytest.mark.parametrize("sql,reason", BLOCKED)
def test_block_message_is_one_clean_line(sql, reason):
    message = validate(sql).message
    assert message and "\n" not in message
    assert "Traceback" not in message and "\x1b" not in message


def test_blocked_message_names_the_table_and_the_allowed_ones():
    message = validate("SELECT * FROM customer_contacts").message
    assert "customer_contacts" in message and "tickets" in message


def test_allowed_verdict_lists_the_real_tables_not_cte_names():
    verdict = validate("WITH x AS (SELECT * FROM tickets) SELECT * FROM x JOIN sites USING (site_id)")
    assert verdict.tables == {"tickets", "sites"}
