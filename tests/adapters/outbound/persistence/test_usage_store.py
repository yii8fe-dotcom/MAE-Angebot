import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from app.adapters.outbound.persistence.usage_store import UsageStore
from app.application.analysis.prompts.prompt_registry import PROMPTS
from app.domain.token_usage import STEP_KINDS, RunStart, UsageEntry, usage_step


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
        "kind": None,
        "duration_ms": None,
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


NOON = datetime(2026, 12, 17, 12, tzinfo=UTC)
SETTINGS = {"evaluation": {"model": "strong"}, "scoring": {"model": "cheap"}}


def timed(kind, end, seconds, **changes):
    at = (NOON + timedelta(seconds=end)).isoformat()
    return entry(kind=kind, at=at, duration_ms=seconds * 1000, **changes)


def start(store, run_id="run", project="a", minute=0):
    started = (NOON + timedelta(minutes=minute)).isoformat()
    store.start_run(RunStart(run_id, project, started, SETTINGS))


def test_a_run_reports_models_credits_and_time_of_every_step(tmp_path):
    store = UsageStore(tmp_path)
    start(store)
    store.add(timed("criterion_scoring", 100, 10, nano_credits=3e9, model="cheap"))
    # Two parallel calls from 0 to 10 and from 5 to 12, then one from 20 to 25.
    store.add(timed("comparison_batch", 10, 10, nano_credits=1e9, model="strong"))
    store.add(timed("comparison_batch", 12, 7, nano_credits=1e9, model="strong"))
    store.add(timed("comparison_batch_correction", 25, 5, model="strong"))
    # Completely inside the second call: adds no time.
    store.add(timed("comparison_batch", 11, 1, model="strong"))
    store.add(timed("comparison_batch", 9, 9, run_id="other run"))
    store.finish_run("run", (NOON + timedelta(seconds=110)).isoformat(), "completed", 110.5)
    [run] = store.runs("a")["runs"]
    assert (run["status"], run["seconds"], run["settings"]) == ("completed", 110.5, SETTINGS)
    assert run["credits"] == 5 and run["calls"] == 5 and run["credit_calls"] == 3
    comparison, scoring = run["steps"]
    assert (comparison["step"], scoring["step"]) == ("comparison", "scoring")
    assert comparison["seconds"] == 17 and scoring["seconds"] == 10
    assert comparison["credits"] == 2 and comparison["models"] == ["strong"]
    assert scoring["credits"] == 3 and scoring["models"] == ["cheap"]


def test_runs_are_listed_newest_first_for_their_own_comparison(tmp_path):
    store = UsageStore(tmp_path)
    for minute in range(14):
        start(store, f"run-{minute}", minute=minute)
    start(store, "foreign", project="b")
    listed = [run["run_id"] for run in store.runs("a")["runs"]]
    assert listed == [f"run-{minute}" for minute in range(13, 1, -1)]


def test_calls_outside_of_runs_are_listed_separately(tmp_path):
    store = UsageStore(tmp_path)
    store.add(entry(run_id=None, area="chat"))
    store.add(entry(run_id=None, kind="weight_advice", nano_credits=1e9))
    result = store.runs("a")
    assert result["runs"] == []
    assert [(s["step"], s["credits"]) for s in result["outside"]] == [
        ("weight_advice", 1),
        ("chat", None),
    ]


def test_a_run_left_open_by_a_closed_application_is_marked_as_interrupted(tmp_path):
    start(UsageStore(tmp_path))
    [run] = UsageStore(tmp_path).runs("a")["runs"]
    assert (run["status"], run["seconds"]) == ("interrupted", None)


def test_a_ledger_of_an_earlier_version_keeps_its_entries(tmp_path):
    with sqlite3.connect(tmp_path / "copilot-usage.sqlite3") as db:
        db.executescript(
            """
            CREATE TABLE calls (at TEXT NOT NULL, project_id TEXT, run_id TEXT, area TEXT NOT NULL,
                model TEXT, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                cache_write_tokens INTEGER, reasoning_tokens INTEGER, nano_credits REAL);
            CREATE TABLE ledger (id INTEGER PRIMARY KEY CHECK (id = 1), since TEXT NOT NULL);
            INSERT INTO ledger VALUES (1, '2026-12-01T00:00:00+00:00');
            INSERT INTO calls VALUES ('2026-12-01T00:00:00+00:00', 'a', 'old', 'analysis',
                'fixture', 10, 5, 0, 0, 0, NULL);
            """
        )
    db.close()
    store = UsageStore(tmp_path)
    store.add(entry(kind="mapping", duration_ms=5))
    summary = UsageStore(tmp_path).summary("a")
    assert summary["since"] == "2026-12-01T00:00:00+00:00"
    assert summary["comparison"]["total_tokens"] == 1215


def test_every_kind_of_model_call_belongs_to_one_step():
    kinds = [kind for group in STEP_KINDS.values() for kind in group]
    assert sorted(kinds) == sorted(PROMPTS)
    assert usage_step("chat", None) == "chat" and usage_step("analysis", "unknown") == "analysis"


def test_run_settings_are_stored_as_names_only(tmp_path):
    store = UsageStore(tmp_path)
    start(store)
    with sqlite3.connect(store.database) as db:
        [(stored,)] = db.execute("SELECT settings FROM runs")
    assert json.loads(stored) == SETTINGS
