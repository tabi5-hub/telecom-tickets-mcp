"""Layer 1 of 2: check a SQL string before it reaches the database.

The rules, in order (the first failure wins and gives a reason code):
- empty                 nothing to run
- parse_error           sqlglot (sqlite dialect) cannot parse it
- multiple_statements   more than one statement ("SELECT 1; DROP TABLE tickets")
- not_select            the statement is not a SELECT / WITH ... SELECT / UNION ...
- table_function        a table-valued function such as pragma_table_info('tickets')
- schema_not_allowed    a database other than main, e.g. temp.x or an attached db
- system_table          sqlite_master, sqlite_schema, any sqlite_* table
- table_not_allowed     any table missing from the allowlist (customer_contacts, unknown names)

CTE names are not tables: `WITH x AS (...) SELECT * FROM x` is fine, but every table read
inside the CTE body is checked. Layer 2 (db.py) enforces the same allowlist inside SQLite.
"""

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from .schema import ALLOWED_NAMES


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str | None
    message: str
    tables: frozenset[str] = frozenset()


def _block(reason: str, message: str) -> Verdict:
    return Verdict(False, reason, message)


def _short(error: Exception) -> str:
    """First line of a parser error, without sqlglot's ANSI underline codes."""
    text = str(error).splitlines()[0] if str(error) else type(error).__name__
    return text.replace("\x1b[4m", "").replace("\x1b[0m", "")[:200]


def validate(sql: str) -> Verdict:
    if not sql or not sql.strip():
        return _block("empty", "The query is empty.")
    try:
        statements = [st for st in sqlglot.parse(sql, read="sqlite") if st is not None]
    except (ParseError, TokenError) as error:
        return _block("parse_error", f"Could not parse the SQL: {_short(error)}")
    if not statements:
        return _block("empty", "The query is empty.")
    if len(statements) > 1:
        return _block("multiple_statements",
                      f"Only one statement is allowed; found {len(statements)}.")
    root = statements[0]
    if not isinstance(root, exp.Query):
        return _block("not_select",
                      f"Only SELECT queries are allowed; got: {root.key.upper()}.")
    if any(root.find_all(exp.Pragma, exp.Attach, exp.Detach)):
        return _block("not_select", "PRAGMA, ATTACH and DETACH are not allowed.")

    cte_names = {cte.alias_or_name.lower() for cte in root.find_all(exp.CTE)}
    tables = set()
    for table in root.find_all(exp.Table):
        name = table.name.lower()
        if not name:
            return _block("table_function",
                          f"Table-valued functions are not allowed: {_short_sql(table)}.")
        if (table.db and table.db.lower() != "main") or table.catalog:
            return _block("schema_not_allowed",
                          f"Only the main database is allowed: {table.db}.{table.name}.")
        if name.startswith("sqlite_"):
            return _block("system_table", f"System tables are not allowed: {table.name}.")
        if name in cte_names and not table.db:
            continue
        if name not in ALLOWED_NAMES:
            allowed = ", ".join(sorted(ALLOWED_NAMES))
            return _block("table_not_allowed",
                          f"Table '{table.name}' is not allowed. Allowed tables: {allowed}.")
        tables.add(name)
    return Verdict(True, None, "ok", frozenset(tables))


def _short_sql(node: exp.Expression) -> str:
    return node.sql(dialect="sqlite")[:80]
