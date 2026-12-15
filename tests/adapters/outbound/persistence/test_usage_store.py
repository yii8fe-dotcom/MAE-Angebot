import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from app.adapters.outbound.persistence.usage_store import UsageStore
from app.domain.token_usage import UsageEntry


def entry(project="a", **changes):
    values = {
        "at": datetime.now(UTC).isoformat(),
        "project_id": project,
        "run_id": "run",
        "area": "analysis",
        "model": "fixture",
        "input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_tokens": 400,
        "cache_write_tokens": None,
        "reasoning_tokens": 50,
        "nano_credits": None,
        **changes,
    }
    return UsageEntry(**values)


def test_totals_count_cache_and_reasoning_once_and_survive_a_restart(tmp_path):
    store = UsageStore(tmp_path)
    since = store.summary("a")["since"]
    store.add(entry())
    store.add(entry(area="chat", input_tokens=10, output_tokens=5, cache_read_tokens=0))
    store.add(entry(project="b", input_tokens=7, output_tokens=0))
    reopened = UsageStore(tmp_path)
    summary = reopened.summary("a")
    assert summary["since"] == since
    comparison = summary["comparison"]
    assert comparison["total_tokens"] == 1215 and comparison["calls"] == 2
    assert comparison["cache_read_tokens"] == 400 and comparison["reasoning_tokens"] == 100
    assert {a["area"]: a["total_tokens"] for a in comparison["areas"]} == {
        "analysis": 1200,
        "chat": 15,
    }
    assert summary["today"]["total_tokens"] == 1222
    assert reopened.summary("b")["comparison"]["total_tokens"] == 7


def test_calls_without_numbers_are_counted_separately(tmp_path):
    store = UsageStore(tmp_path)
    store.add(entry())
    store.add(entry(input_tokens=None, output_tokens=None, cache_read_tokens=None))
    comparison = store.summary("a")["comparison"]
    assert comparison["calls"] == 2 and comparison["incomplete_calls"] == 1
    assert comparison["total_tokens"] == 1200


def test_credits_are_absent_until_copilot_reports_them(tmp_path):
    store = UsageStore(tmp_path)
    store.add(entry())
    assert store.summary("a")["comparison"]["credits"] is None
    store.add(entry(nano_credits=1_500_000_000.0))
    store.add(entry(nano_credits=250_000_000.0))
    comparison = store.summary("a")["comparison"]
    assert comparison["credits"] == 1.75 and comparison["credit_calls"] == 2
    store.add(entry(area="chat"))
    areas = {a["area"]: a["credits"] for a in store.summary("a")["comparison"]["areas"]}
    assert areas == {"analysis": 1.75, "chat": None}


def test_the_month_starts_with_the_credit_reset_in_utc(tmp_path):
    store = UsageStore(tmp_path)
    reset = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for moment in (reset - timedelta(seconds=1), reset):
        store.add(entry(at=moment.isoformat(), nano_credits=1e9))
    summary = store.summary("a")
    assert summary["month"]["credits"] == 1 and summary["comparison"]["credits"] == 2


def test_today_starts_at_local_midnight(tmp_path):
    store = UsageStore(tmp_path)
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    for moment in (midnight - timedelta(seconds=1), midnight, midnight + timedelta(microseconds=5)):
        store.add(entry(project=None, at=moment.astimezone(UTC).isoformat()))
    summary = store.summary("a")
    assert summary["today"]["calls"] == 2
    assert summary["comparison"]["calls"] == 0 and summary["comparison"]["total_tokens"] == 0


def test_parallel_calls_are_all_recorded(tmp_path):
    store = UsageStore(tmp_path)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: store.add(entry()), range(64)))
    assert store.summary("a")["comparison"]["calls"] == 64


def test_the_ledger_has_no_column_for_contents(tmp_path):
    store = UsageStore(tmp_path)
    with sqlite3.connect(store.database) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(calls)")}
    assert columns == set(UsageEntry.__dataclass_fields__)
