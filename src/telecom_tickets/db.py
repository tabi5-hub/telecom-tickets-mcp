"""Layer 2 of 2: a SQLite connection that can only read allowlisted tables.

Even if the validator (layer 1) had a bug, this connection refuses writes and blocked tables:
- the file is opened with mode=ro (the OS-level file handle is read-only),
- PRAGMA query_only=ON (SQLite refuses any write),
- an authorizer that denies every action except reading allowlisted tables in "main".
On top: a row limit (truncated=True when there were more rows) and a time limit.
"""

import sqlite3
import time
from pathlib import Path

from .schema import ALLOWED_NAMES

PROGRESS_STEPS = 10_000  # SQLite VM instructions between deadline checks

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}
_DENIED_FUNCTIONS = {"load_extension"}


class QueryBlocked(Exception):
    """A query the database refused or stopped. `reason` is a short code, `message` plain words."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason, self.message = reason, message


def make_authorizer(real_tables: frozenset[str]):
    """Build the authorizer. `real_tables` are the database's own table and view names (read
    once, before the authorizer is installed), used to tell real tables from CTE names."""

    def authorizer(action, arg1, arg2, db_name, _trigger):
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            # arg1 = table, arg2 = column ('' for count(*)). db_name is "main" for real column
            # reads and None for count(*) and for reads of a materialized CTE.
            table = (arg1 or "").lower()
            if table in ALLOWED_NAMES and db_name in ("main", None):
                return sqlite3.SQLITE_OK
            if db_name is None and table not in real_tables and not table.startswith("sqlite_"):
                return sqlite3.SQLITE_OK  # a CTE: nothing real behind the name
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            # arg2 = function name
            if (arg2 or "").lower() in _DENIED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorizer


def connect_readonly(path: Path) -> sqlite3.Connection:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}. Build it with: uv run tt-seed")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    # Both statements must run before the authorizer is installed: it denies PRAGMA and
    # reading sqlite_master.
    conn.execute("PRAGMA query_only=ON")
    real_tables = frozenset(name.lower() for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"))
    conn.set_authorizer(make_authorizer(real_tables))
    return conn


def _map_error(error: sqlite3.Error, timeout_s: float) -> QueryBlocked:
    text = (str(error).splitlines() or [""])[0]
    lower = text.lower()
    if "interrupted" in lower:
        return QueryBlocked("timeout", f"The query took longer than {timeout_s:g} s and was stopped.")
    if "not authorized" in lower or "prohibited" in lower:
        return QueryBlocked("denied_by_database", f"The database refused this query: {text}.")
    if "readonly" in lower or "read-only" in lower or "query_only" in lower:
        return QueryBlocked("read_only", "The database is read-only.")
    return QueryBlocked("sql_error", f"SQL error: {text}.")


def execute_limited(conn: sqlite3.Connection, sql: str, max_rows: int,
                    timeout_s: float) -> tuple[list[str], list[list], bool]:
    """Run one query. Returns (columns, rows, truncated). Raises QueryBlocked."""
    deadline = time.monotonic() + timeout_s
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, PROGRESS_STEPS)
    try:
        cursor = conn.execute(sql)
        columns = [d[0] for d in cursor.description or []]
        rows = cursor.fetchmany(max_rows + 1)
        cursor.close()
    except sqlite3.Error as error:
        raise _map_error(error, timeout_s) from None
    except (ValueError, OverflowError) as error:  # e.g. "You can only execute one statement"
        raise QueryBlocked("sql_error", f"SQL error: {error}.") from None
    finally:
        conn.set_progress_handler(None, 0)
    truncated = len(rows) > max_rows
    return columns, [list(r) for r in rows[:max_rows]], truncated
