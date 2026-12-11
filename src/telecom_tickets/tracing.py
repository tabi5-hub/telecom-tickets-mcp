"""Langfuse tracing for the MCP server (and the eval), started once per process.

The approach from project 2 (kyc-due-diligence-agent), copied, not imported:
- `init_tracing()` is safe to call many times. Without both Langfuse keys it does nothing, so
  tests and a fresh clone run without tracing.
- It never prints. The server's stdout is the JSON-RPC stream; Langfuse logs go to the
  `langfuse` logger, which the server sends to stderr.
- `shutdown()` flushes pending spans. `main()` calls it, and atexit is the backup.

Each tool call is one span, `tool.<name>`. Metadata goes only through span attributes named
`langfuse.observation.metadata.<key>`, and only these keys: sql, row_count, truncated,
blocked_reason, answered_by_model, fallback_used. Never keys, never row contents, never
the ticket text.

Environment: the eval sets the Langfuse environment to "eval" (`init_tracing("eval")`), so
eval traces do not mix with Claude Code and adk web traces. A LANGFUSE_TRACING_ENVIRONMENT
you set yourself wins.
"""

import atexit
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace

logger = logging.getLogger(__name__)

REQUIRED = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
LANGFUSE_META = "langfuse.observation.metadata."
METADATA_KEYS = frozenset({"sql", "row_count", "truncated", "blocked_reason",
                           "answered_by_model", "fallback_used"})

_client = None  # the Langfuse client once tracing is on


def enabled() -> bool:
    return _client is not None


def set_environment(environment: str | None) -> str | None:
    """Set the Langfuse environment for this process unless the user already set one. Must run
    before the client exists: the client reads the variable once."""
    if environment and not os.environ.get("LANGFUSE_TRACING_ENVIRONMENT"):
        os.environ["LANGFUSE_TRACING_ENVIRONMENT"] = environment
    return os.environ.get("LANGFUSE_TRACING_ENVIRONMENT")


def init_tracing(environment: str | None = None, *, client=None) -> bool:
    """Turn tracing on. Returns True if tracing is on after the call. `client` lets a test pass
    a Langfuse client wired to an in-memory exporter."""
    global _client
    if _client is not None:
        return True  # already on: do nothing
    if client is None:
        if not all(os.environ.get(name) for name in REQUIRED):
            logger.info("Langfuse keys not set: tracing is off")
            return False
        set_environment(environment)
        from langfuse import get_client  # reads LANGFUSE_* from the environment
        client = get_client()
    _client = client
    atexit.register(shutdown)
    logger.info("Langfuse tracing is on")
    return True


def shutdown() -> None:
    """Flush pending spans and stop the client. Safe to call many times."""
    global _client
    client, _client = _client, None
    if client is None:
        return
    try:
        client.shutdown()
    except Exception as error:  # noqa: BLE001 - tracing must never break the server's exit
        logger.warning("Langfuse flush failed: %s", type(error).__name__)


class ToolSpan:
    """Writes the allowed metadata keys on the current span. Does nothing when tracing is off."""

    def __init__(self, span: trace.Span | None):
        self._span = span

    def set(self, key: str, value: Any) -> None:
        if key not in METADATA_KEYS:
            raise ValueError(f"metadata key {key!r} is not allowed")
        if self._span is None or value is None:
            return
        self._span.set_attribute(LANGFUSE_META + key, value)


@contextmanager
def tool_span(tool: str) -> Iterator[ToolSpan]:
    """One span per tool call, named tool.<tool>."""
    if _client is None:
        yield ToolSpan(None)
        return
    with _client.start_as_current_observation(name=f"tool.{tool}", as_type="span"):
        yield ToolSpan(trace.get_current_span())


def record_answer(span: ToolSpan, answer: dict[str, Any]) -> None:
    """Metadata for an ask_tickets answer (a text_to_sql.Answer as a dict)."""
    span.set("sql", answer.get("sql"))
    span.set("answered_by_model", answer.get("model") or "none")
    span.set("fallback_used", bool(answer.get("fallback_used")))
    if answer.get("status") == "ok":
        span.set("row_count", answer.get("row_count", 0))
        span.set("truncated", bool(answer.get("truncated")))
    else:
        span.set("blocked_reason", answer.get("reason") or answer.get("status"))
