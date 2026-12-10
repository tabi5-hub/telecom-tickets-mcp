"""File locations, resolved from this file and never from the current working directory.

Claude Code and the ADK agent start the server as a subprocess from wherever they run, so a
relative path like "data/telecom.db" would point at the wrong place.
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
DEFAULT_DB = DATA_DIR / "telecom.db"
ENV_FILE = ROOT / ".env"


def db_path() -> Path:
    """The database to serve. TT_DB_PATH overrides the default (tests use a temp copy)."""
    override = os.environ.get("TT_DB_PATH")
    return Path(override) if override else DEFAULT_DB
