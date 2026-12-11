"""Test setup: build the database once per test session into a temp folder.

No test reads .env, calls a model or uses the network. TT_DB_PATH points every test at the
temp copy, so the committed data/telecom.db is never touched.
"""

import sqlite3

import pytest

from telecom_tickets import seed


@pytest.fixture(scope="session")
def db_file(tmp_path_factory):
    return seed.build(tmp_path_factory.mktemp("db") / "telecom.db")


@pytest.fixture(autouse=True)
def _use_temp_db(db_file, monkeypatch):
    monkeypatch.setenv("TT_DB_PATH", str(db_file))
    for name in ("TT_MAX_ROWS", "TT_QUERY_TIMEOUT_S", "TT_MODEL", "TT_FALLBACK_MODEL", "TT_MAX_RPM",
                 "GOOGLE_API_KEY", "GEMINI_API_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
                 "LANGFUSE_BASE_URL", "LANGFUSE_TRACING_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def raw(db_file):
    """A normal read-write connection for checking the data (not the safety layer)."""
    conn = sqlite3.connect(db_file)
    yield conn
    conn.close()
