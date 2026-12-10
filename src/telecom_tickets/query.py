"""The single entry point for running SQL: validator (layer 1), then the locked-down
connection (layer 2). The MCP tools and the eval call only `run_query`.

It never raises for bad or hostile SQL: it returns ok=False with a reason code and a
one-line message, never a stack trace.
"""

import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .db import QueryBlocked, connect_readonly, execute_limited
from .paths import db_path
from .validator import validate

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 200
DEFAULT_TIMEOUT_S = 2.0


@dataclass
class QueryResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    reason: str | None = None
    message: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def max_rows_setting() -> int:
    return int(os.environ.get("TT_MAX_ROWS") or DEFAULT_MAX_ROWS)


def timeout_setting() -> float:
    return float(os.environ.get("TT_QUERY_TIMEOUT_S") or DEFAULT_TIMEOUT_S)


def blocked(reason: str, message: str) -> QueryResult:
    return QueryResult(ok=False, reason=reason, message=message)


def run_query(sql: str, *, db: Path | None = None, max_rows: int | None = None,
              timeout_s: float | None = None) -> QueryResult:
    max_rows = max_rows if max_rows is not None else max_rows_setting()
    timeout_s = timeout_s if timeout_s is not None else timeout_setting()

    verdict = validate(sql)
    if not verdict.ok:
        logger.info("Blocked by validator (%s)", verdict.reason)
        return blocked(verdict.reason, verdict.message)
    try:
        conn = connect_readonly(db or db_path())
    except FileNotFoundError as error:
        return blocked("no_database", str(error))
    try:
        columns, rows, truncated = execute_limited(conn, sql, max_rows, timeout_s)
    except QueryBlocked as error:
        logger.info("Blocked by database (%s)", error.reason)
        return blocked(error.reason, error.message)
    finally:
        conn.close()
    return QueryResult(ok=True, columns=columns, rows=rows, row_count=len(rows), truncated=truncated,
                       message="ok" if not truncated else
                       f"Showing the first {max_rows} rows; there are more. Add a WHERE or LIMIT.")
