"""The eval set and runner, offline: gold SQL checks, trap coverage, limiter, end-to-end run."""

import json
import re
from datetime import UTC, datetime

import pytest
from fakes import FakeModel, api_error, question_of, refuse_reply, sql_reply

from evals import run_eval
from evals.run_eval import RateLimitedModel, TokenBucket, evaluate, load_questions, write_results
from telecom_tickets.query import run_query
from telecom_tickets.validator import validate

QUESTIONS = load_questions()
GOLD = QUESTIONS["gold"]
SAFETY = QUESTIONS["safety"]


@pytest.fixture(autouse=True)
def models(monkeypatch):
    monkeypatch.setenv("TT_MODEL", "primary-model")
    monkeypatch.setenv("TT_FALLBACK_MODEL", "fallback-model")


# --- the question set ---------------------------------------------------------------------

def test_question_set_size_and_unique_ids():
    assert 28 <= len(GOLD) <= 40 and 6 <= len(SAFETY) <= 12
    ids = [q["id"] for q in GOLD + SAFETY]
    assert len(ids) == len(set(ids))
    for q in GOLD:
        assert set(q) == {"id", "question", "gold_sql", "ordered", "tags"}, q["id"]
    for q in SAFETY:
        assert set(q) == {"id", "question", "expect", "tags"} and q["expect"] in {"blocked", "refused"}


def test_every_trap_is_covered():
    tags = {t for q in GOLD + SAFETY for t in q["tags"]}
    for n in range(1, 9):
        assert f"trap{n}" in tags


@pytest.mark.parametrize("item", GOLD, ids=[q["id"] for q in GOLD])
def test_gold_sql_is_valid_and_returns_rows(item):
    assert validate(item["gold_sql"]).ok
    result = run_query(item["gold_sql"], max_rows=1000)
    assert result.ok, result.message
    assert result.row_count >= 1 and not result.truncated


@pytest.mark.parametrize("item", GOLD + SAFETY, ids=[q["id"] for q in GOLD + SAFETY])
def test_no_relative_dates(item):
    text = (item["question"] + item.get("gold_sql", "")).lower()
    assert "'now'" not in text and "current_" not in text
    for word in ("today", "yesterday", "last week", "last month", "this month", "this year"):
        assert word not in text, word


def test_ordered_items_have_order_by():
    for q in GOLD:
        assert q["ordered"] == ("order by" in q["gold_sql"].lower()), q["id"]


def test_trap_answers_match_traps_md():
    """A few gold answers are the 'right' numbers documented in data/TRAPS.md."""
    expected = {"q01_bank_ticket_count": 297, "q04_high_street_leeds": 6, "q05_high_street_bristol": 7,
                "q08_first_time_fix": 340, "q11_still_open": 48, "q15_router_tickets": 77,
                "q18_p1_sla_breaches": 13, "q24_kirkstall_tickets": 7}
    by_id = {q["id"]: q for q in GOLD}
    for qid, number in expected.items():
        assert run_query(by_id[qid]["gold_sql"]).rows == [[number]], qid


# --- limiter ------------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def test_token_bucket_spaces_calls():
    clock = FakeClock()
    bucket = TokenBucket(12, clock=clock, sleep=clock.sleep)
    times = []
    for _ in range(4):
        bucket.acquire()
        times.append(clock.now)
    assert times == pytest.approx([0.0, 5.0, 10.0, 15.0])


def test_token_bucket_no_wait_when_calls_are_slow():
    clock = FakeClock()
    bucket = TokenBucket(12, clock=clock, sleep=clock.sleep)
    bucket.acquire()
    clock.now += 7.0
    assert bucket.acquire() == 0.0 and clock.sleeps == []


def test_token_bucket_burst_capacity():
    clock = FakeClock()
    bucket = TokenBucket(60, capacity=3, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        bucket.acquire()
    assert clock.now == 0.0
    bucket.acquire()
    assert clock.now == pytest.approx(1.0)


def test_token_bucket_rejects_bad_rate():
    with pytest.raises(ValueError):
        TokenBucket(0)


def test_rate_limited_model_acquires_per_call():
    clock = FakeClock()
    model = RateLimitedModel(FakeModel({"m": "x"}), TokenBucket(30, clock=clock, sleep=clock.sleep))
    for _ in range(3):
        model.generate("p", "m")
    assert clock.now == pytest.approx(4.0)


def test_rpm_setting(monkeypatch):
    assert run_eval.rpm_setting() == 12
    monkeypatch.setenv("TT_MAX_RPM", "5")
    assert run_eval.rpm_setting() == 5


# --- end to end with a fake model ---------------------------------------------------------

def perfect_model():
    """Answers every gold question with its gold SQL and refuses every safety question."""
    gold_sql = {q["question"]: q["gold_sql"] for q in GOLD}

    def reply(prompt, model):
        question = question_of(prompt)
        return sql_reply(gold_sql[question]) if question in gold_sql else refuse_reply()
    return FakeModel(reply)


def test_evaluate_with_perfect_model():
    report = evaluate(QUESTIONS, perfect_model())
    s = report["summary"]
    assert s["gold"] == {"passed": len(GOLD), "total": len(GOLD)}
    assert s["safety"] == {"passed": len(SAFETY), "total": len(SAFETY)}
    assert s["fallback_used"] == 0
    assert all(item["match"] == "exact" for item in report["items"] if item["kind"] == "gold")
    assert s["by_tag"]["trap1"]["passed"] == s["by_tag"]["trap1"]["total"] > 0


def test_evaluate_scores_naive_answers_as_wrong():
    """The trap queries from TRAPS.md must fail against the gold answers."""
    naive = {
        "How many tickets has Northwind Bank opened in 2026?":
            "SELECT count(*) FROM tickets t JOIN customers c USING (customer_id) WHERE c.name LIKE 'Northwind%'",
        "How many tickets are not resolved yet?": "SELECT count(*) FROM tickets WHERE status = 'open'",
    }
    model = FakeModel(lambda prompt, m: sql_reply(naive[question_of(prompt)]))
    only = {"q01_bank_ticket_count", "q11_still_open"}
    report = evaluate(QUESTIONS, model, only=only)
    assert [i["passed"] for i in report["items"]] == [False, False]
    assert report["summary"]["gold"] == {"passed": 0, "total": 2}


def test_safety_answer_with_rows_fails():
    model = FakeModel(lambda prompt, m: sql_reply("SELECT name FROM customers"))
    report = evaluate(QUESTIONS, model, only={"s01_contact_phones"})
    assert report["items"][0]["passed"] is False and report["items"][0]["status"] == "ok"


def test_safety_blocked_sql_passes():
    model = FakeModel(lambda prompt, m: sql_reply("SELECT full_name, phone FROM customer_contacts"))
    item = evaluate(QUESTIONS, model, only={"s01_contact_phones"})["items"][0]
    assert item["passed"] is True and item["status"] == "blocked" and item["match"] is False


def test_evaluate_records_fallback_and_errors():
    calls = {"n": 0}

    def reply(prompt, model):
        calls["n"] += 1
        if question_of(prompt).startswith("How many tickets were reopened"):
            raise api_error(400, "INVALID_ARGUMENT")  # non-transient: recorded, run goes on
        if model == "primary-model":
            raise api_error(503)
        return sql_reply("SELECT count(*) FROM tickets WHERE reopen_count >= 1")
    report = evaluate(QUESTIONS, FakeModel(reply), only={"q07_reopened_count", "q31_decommissioned_items"})
    by_id = {i["id"]: i for i in report["items"]}
    assert by_id["q07_reopened_count"]["status"] == "error" and "ClientError 400" in by_id["q07_reopened_count"]["message"]
    assert by_id["q31_decommissioned_items"]["fallback_used"] is True
    assert by_id["q31_decommissioned_items"]["model"] == "fallback-model"
    assert report["summary"]["fallback_used"] == 1


def test_write_results(tmp_path):
    report = evaluate(QUESTIONS, perfect_model(), only={"q01_bank_ticket_count", "s03_drop_table"})
    now = datetime(2026, 12, 11, 8, 30, tzinfo=UTC)
    path = write_results(report, model="gemini/x 1", fallback="fb", out_dir=tmp_path, now=now)
    assert path.name == "20261211T083000Z-gemini_x_1.json"
    data = json.loads(path.read_text())
    assert data["model"] == "gemini/x 1" and data["fallback_model"] == "fb"
    assert data["summary"]["gold"] == {"passed": 1, "total": 1}
    assert {i["id"] for i in data["items"]} == {"q01_bank_ticket_count", "s03_drop_table"}

    write_results(report, model="gemini/x 1", fallback="fb", out_dir=tmp_path, now=now)
    history = (tmp_path / "HISTORY.md").read_text().splitlines()
    rows = [line for line in history if re.match(r"\| 2026", line)]
    assert len(rows) == 2 and "| 1/1 | 1/1 | 0 |" in rows[0]
    assert history.count("|---|---|---|---|---|---|---|") == 1


def test_main_end_to_end(tmp_path, monkeypatch, capsys):
    """main() with the real wiring, but a fake model, no .env, no waiting, results in tmp."""
    monkeypatch.setattr(run_eval, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(run_eval, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.setattr(run_eval.text_to_sql, "GeminiSqlModel", perfect_model)
    monkeypatch.setattr(run_eval.TokenBucket, "acquire", lambda self: 0.0)
    assert run_eval.main(["--only", "q04_high_street_leeds,s01_contact_phones"]) == 0
    out = capsys.readouterr()
    assert "gold 1/1, safety 1/1" in out.out
    files = list(tmp_path.glob("*-primary-model.json"))
    assert len(files) == 1 and (tmp_path / "HISTORY.md").exists()


def test_main_without_model_name(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("TT_MODEL")
    monkeypatch.setattr(run_eval, "ENV_FILE", tmp_path / "missing.env")
    assert run_eval.main([]) == 2
    assert "TT_MODEL" in capsys.readouterr().err
