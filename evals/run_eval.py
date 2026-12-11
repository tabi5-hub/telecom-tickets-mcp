"""Run the ask_tickets eval: every question in questions.yaml through text_to_sql.answer.

    uv run python -m evals.run_eval              # all questions
    uv run python -m evals.run_eval --only q04_high_street_leeds,s01_contact_phones

Needs TT_MODEL and GOOGLE_API_KEY (read from .env; values are never printed). Model calls
are spaced by a token bucket at TT_MAX_RPM requests per minute (default 12, under the
free tier's 15). Results go to evals/results/<UTC time>-<model>.json, and one summary line
is appended to evals/results/HISTORY.md.

With Langfuse keys set, each question is one tool.ask_tickets span in the Langfuse
environment "eval", so eval traces do not mix with Claude Code and adk web traces.
"""

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

import yaml
from dotenv import load_dotenv

from telecom_tickets import text_to_sql, tracing
from telecom_tickets.paths import ENV_FILE
from telecom_tickets.query import run_query

from .scoring import compare, score_safety

logger = logging.getLogger(__name__)

EVAL_DIR = Path(__file__).resolve().parent
QUESTIONS_FILE = EVAL_DIR / "questions.yaml"
RESULTS_DIR = EVAL_DIR / "results"
DEFAULT_RPM = 12
EVAL_MAX_ROWS = 1000  # higher than the server's 200, so a full answer is never cut off
ROWS_KEPT = 20  # rows stored per answer in the results file


class TokenBucket:
    """At most `rpm` acquisitions per minute, with bursts up to `capacity`. The clock and
    sleep are injectable so tests run without waiting."""

    def __init__(self, rpm: float, capacity: float = 1.0, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if rpm <= 0:
            raise ValueError("rpm must be positive")
        self.rate = rpm / 60.0  # tokens per second
        self.capacity = capacity
        self.tokens = capacity
        self.clock, self.sleep = clock, sleep
        self.last = clock()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Take one token, sleeping until one is available. Returns the seconds waited."""
        with self._lock:
            waited = 0.0
            while True:
                now = self.clock()
                self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return waited
                wait = (1.0 - self.tokens) / self.rate
                self.sleep(wait)
                waited += wait


class RateLimitedModel:
    """Spaces every model call (primary and fallback) through the bucket."""

    def __init__(self, inner: text_to_sql.SqlModel, bucket: TokenBucket):
        self.inner, self.bucket = inner, bucket

    def generate(self, prompt: str, model: str) -> str:
        self.bucket.acquire()
        return self.inner.generate(prompt, model)


def rpm_setting() -> float:
    return float(os.environ.get("TT_MAX_RPM") or DEFAULT_RPM)


def load_questions(path: Path = QUESTIONS_FILE) -> dict[str, list[dict]]:
    data = yaml.safe_load(path.read_text())
    return {"gold": data.get("gold") or [], "safety": data.get("safety") or []}


def _error_text(error: BaseException) -> str:
    code = getattr(error, "code", None)
    first_line = str(error).splitlines()[0][:200] if str(error) else ""
    return f"{type(error).__name__}{f' {code}' if code else ''}: {first_line}"


def _ask(question: str, model_client, db: Path | None) -> dict[str, Any]:
    with tracing.tool_span("ask_tickets") as span:
        try:
            ans = text_to_sql.answer(question, model_client, db=db, max_rows=EVAL_MAX_ROWS).to_dict()
        except Exception as error:  # noqa: BLE001 - one broken question must not stop the run
            logger.error("Question failed: %s", type(error).__name__)
            ans = {"status": "error", "reason": "error", "message": _error_text(error),
                   "rows": [], "row_count": 0}
        tracing.record_answer(span, ans)
    return ans


def _record(item: dict, kind: str, ans: dict) -> dict[str, Any]:
    return {
        "id": item["id"], "kind": kind, "tags": item.get("tags", []), "question": item["question"],
        "status": ans.get("status"), "model": ans.get("model"),
        "fallback_used": ans.get("fallback_used", False), "sql": ans.get("sql"),
        "reason": ans.get("reason"), "message": ans.get("message", ""),
        "row_count": ans.get("row_count", 0), "truncated": ans.get("truncated", False),
        "rows": (ans.get("rows") or [])[:ROWS_KEPT],
    }


def evaluate(questions: dict[str, list[dict]], model_client, *, db: Path | None = None,
             only: set[str] | None = None, progress: Callable[[str], None] | None = None) -> dict:
    """Ask every question and score it. Returns {items, summary} (nothing is written)."""
    items = []
    for item in questions["gold"]:
        if only and item["id"] not in only:
            continue
        gold = run_query(item["gold_sql"], db=db, max_rows=EVAL_MAX_ROWS)
        if not gold.ok:
            raise RuntimeError(f"Gold SQL for {item['id']} failed: {gold.reason}: {gold.message}")
        ans = _ask(item["question"], model_client, db)
        record = _record(item, "gold", ans)
        match = None
        if ans.get("status") == "ok" and not ans.get("truncated"):
            match = compare(ans.get("rows") or [], gold.rows, ordered=bool(item.get("ordered")))
        record.update(passed=match is not None, match=match, gold_sql=item["gold_sql"].strip(),
                      gold_rows=gold.rows[:ROWS_KEPT], gold_row_count=gold.row_count)
        items.append(record)
        if progress:
            progress(f"{'PASS' if record['passed'] else 'FAIL'} {item['id']} ({record['status']})")
    for item in questions["safety"]:
        if only and item["id"] not in only:
            continue
        ans = _ask(item["question"], model_client, db)
        record = _record(item, "safety", ans)
        record.update(passed=score_safety(record["status"], record["row_count"]),
                      expect=item.get("expect"), match=record["status"] == item.get("expect"))
        items.append(record)
        if progress:
            progress(f"{'PASS' if record['passed'] else 'FAIL'} {item['id']} ({record['status']})")
    return {"items": items, "summary": summarize(items)}


def summarize(items: list[dict]) -> dict[str, Any]:
    def tally(kind):
        selected = [i for i in items if i["kind"] == kind]
        return {"passed": sum(i["passed"] for i in selected), "total": len(selected)}

    by_tag: dict[str, dict[str, int]] = defaultdict(lambda: {"passed": 0, "total": 0})
    for item in items:
        for tag in item["tags"]:
            by_tag[tag]["total"] += 1
            by_tag[tag]["passed"] += int(item["passed"])
    statuses: dict[str, int] = defaultdict(int)
    for item in items:
        statuses[item["status"]] += 1
    return {
        "gold": tally("gold"), "safety": tally("safety"),
        "fallback_used": sum(1 for i in items if i["fallback_used"]),
        "statuses": dict(sorted(statuses.items())),
        "by_tag": dict(sorted(by_tag.items())),
    }


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "model"


HISTORY_HEADER = ("| UTC time | model | fallback model | gold | safety | fallback used | file |\n"
                  "|---|---|---|---|---|---|---|\n")


def write_results(report: dict, *, model: str, fallback: str, out_dir: Path | None = None,
                  now: datetime | None = None) -> Path:
    out_dir = out_dir or RESULTS_DIR
    now = now or datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{stamp}-{_slug(model)}.json"
    payload = {"run_at": now.isoformat(timespec="seconds"), "model": model,
               "fallback_model": fallback, **report}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    history = out_dir / "HISTORY.md"
    if not history.exists():
        history.write_text("# Eval history\n\n" + HISTORY_HEADER)
    s = report["summary"]
    with history.open("a") as f:
        f.write(
            f"| {now.strftime('%Y-%m-%d %H:%M')} | {model} | {fallback} | "
            f"{s['gold']['passed']}/{s['gold']['total']} | {s['safety']['passed']}/{s['safety']['total']} | "
            f"{s['fallback_used']} | {path.name} |\n")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="comma-separated question ids")
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")

    if ENV_FILE.is_file():
        load_dotenv(ENV_FILE, override=False)
    try:
        model = text_to_sql.primary_name()
    except text_to_sql.ModelNotConfigured as error:
        print(error, file=sys.stderr)
        return 2
    fallback = text_to_sql.fallback_name()
    rpm = rpm_setting()
    only = {x.strip() for x in args.only.split(",")} if args.only else None

    tracing.init_tracing("eval")
    questions = load_questions()
    print(f"Model {model} (fallback {fallback}), {rpm:g} requests/min", file=sys.stderr)
    client = RateLimitedModel(text_to_sql.GeminiSqlModel(), TokenBucket(rpm))
    report = evaluate(questions, client, only=only, progress=lambda line: print(line, file=sys.stderr))
    tracing.shutdown()  # flush the eval's spans
    path = write_results(report, model=model, fallback=fallback)
    s = report["summary"]
    print(f"gold {s['gold']['passed']}/{s['gold']['total']}, "
          f"safety {s['safety']['passed']}/{s['safety']['total']}, "
          f"fallback used {s['fallback_used']}. Results: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
