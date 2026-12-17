"""Local ledger of the token usage Copilot reports; numbers only, no contents."""

import json
import sqlite3
from collections import defaultdict
from contextlib import contextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta

from app.domain.models import now
from app.domain.token_usage import STEP_KINDS, RunStart, UsageEntry, usage_step

# Copilot reports cost in nano AI units. GitHub's SDK documentation divides by 1e9 for AI
# Credits, the unit Copilot is billed in (1 AI Credit = 0.01 USD).
NANO = 1_000_000_000
COLUMNS = {
    "at": "TEXT NOT NULL",
    "project_id": "TEXT",
    "run_id": "TEXT",
    "area": "TEXT NOT NULL",
    "model": "TEXT",
    "input_tokens": "INTEGER",
    "output_tokens": "INTEGER",
    "cache_read_tokens": "INTEGER",
    "cache_write_tokens": "INTEGER",
    "reasoning_tokens": "INTEGER",
    "nano_credits": "REAL",
    "kind": "TEXT",
    "duration_ms": "INTEGER",
}
# The comparison table stays readable; older runs remain in the ledger.
RUN_LIMIT = 12
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS calls ({", ".join(f"{name} {kind}" for name, kind in COLUMNS.items())});
CREATE INDEX IF NOT EXISTS calls_project ON calls(project_id);
CREATE INDEX IF NOT EXISTS calls_time ON calls(at);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, started_at TEXT NOT NULL,
    ended_at TEXT, status TEXT NOT NULL, seconds REAL, settings TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_project ON runs(project_id, started_at);
CREATE TABLE IF NOT EXISTS ledger (id INTEGER PRIMARY KEY CHECK (id = 1), since TEXT NOT NULL);
"""
INSERT = f"INSERT INTO calls ({', '.join(COLUMNS)}) VALUES ({', '.join(':' + c for c in COLUMNS)})"
SUMS = (
    "calls",
    "incomplete_calls",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "reasoning_tokens",
    "nano_credits",
    "credit_calls",
)
SELECT = """
SELECT area, COUNT(*), SUM(input_tokens IS NULL OR output_tokens IS NULL),
    SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens), SUM(reasoning_tokens),
    SUM(nano_credits), COUNT(nano_credits)
FROM calls WHERE {} GROUP BY area
"""


def _start_of_today() -> str:
    """Local midnight in the UTC format the entries are stored in."""
    today = datetime.now().astimezone().date()
    return datetime.combine(today, time.min).astimezone(UTC).isoformat()


def _start_of_month() -> str:
    """Included AI Credits reset on the first day of the month at 00:00 UTC."""
    first = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return first.isoformat()


def _totals(rows) -> dict:
    areas = {
        row[0]: dict(zip(SUMS, (value or 0 for value in row[1:]), strict=True)) for row in rows
    }
    total = {name: sum(area[name] for area in areas.values()) for name in SUMS}
    nano = total.pop("nano_credits")
    return {
        **total,
        "total_tokens": total["input_tokens"] + total["output_tokens"],
        # None: Copilot reported no credits at all, which is not the same as zero.
        "credits": nano / NANO if total["credit_calls"] else None,
        "areas": [
            {
                "area": name,
                "calls": area["calls"],
                "total_tokens": area["input_tokens"] + area["output_tokens"],
                "credits": area["nano_credits"] / NANO if area["credit_calls"] else None,
            }
            for name, area in areas.items()
        ],
    }


def _busy_seconds(rows) -> float | None:
    """Time in which at least one of these calls ran; parallel calls count once."""
    spans = []
    for row in rows:
        if row["duration_ms"] is not None:
            end = datetime.fromisoformat(row["at"])
            spans.append((end - timedelta(milliseconds=row["duration_ms"]), end))
    if not spans:
        return None
    total, reached = timedelta(), None
    for start, end in sorted(spans):
        if reached is None or start > reached:
            total, reached = total + (end - start), end
        elif end > reached:
            total, reached = total + (end - reached), end
    return total.total_seconds()


def _sums(rows) -> dict:
    nano = [row["nano_credits"] for row in rows if row["nano_credits"] is not None]
    return {
        "calls": len(rows),
        "total_tokens": sum((r["input_tokens"] or 0) + (r["output_tokens"] or 0) for r in rows),
        "credits": sum(nano) / NANO if nano else None,
        "credit_calls": len(nano),
    }


def _steps(rows) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[usage_step(row["area"], row["kind"])].append(row)
    order = [*STEP_KINDS, *sorted(set(groups) - set(STEP_KINDS))]
    return [
        {
            "step": step,
            **_sums(groups[step]),
            "seconds": _busy_seconds(groups[step]),
            # With automatic model choice only this shows what was really used.
            "models": sorted({row["model"] for row in groups[step] if row["model"]}),
        }
        for step in order
        if step in groups
    ]


class UsageStore:
    def __init__(self, directory):
        self.database = directory / "copilot-usage.sqlite3"
        # A broken ledger must not stop the application; reading reports it instead.
        with suppress(sqlite3.Error), self._connect() as db:
            # Only one application uses this folder: an open run ended with the last one.
            db.execute("UPDATE runs SET status = 'interrupted' WHERE ended_at IS NULL")

    @contextmanager
    def _connect(self):
        # Short timeout: entries are written while an answer is being received.
        db = sqlite3.connect(self.database, timeout=2)
        try:
            db.execute("PRAGMA synchronous=NORMAL")
            with db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
                    db.execute("PRAGMA journal_mode=WAL")
                    db.executescript(SCHEMA)
                    # A ledger of an earlier version keeps its entries and gets new columns.
                    present = {row[1] for row in db.execute("PRAGMA table_info(calls)")}
                    for name in COLUMNS.keys() - present:
                        db.execute(f"ALTER TABLE calls ADD COLUMN {name} {COLUMNS[name]}")
                    db.execute("INSERT OR IGNORE INTO ledger VALUES (1, ?)", (now(),))
                yield db
        finally:
            db.close()

    def add(self, entry: UsageEntry) -> None:
        with self._connect() as db:
            db.execute(INSERT, asdict(entry))

    def summary(self, project_id: str | None) -> dict:
        with self._connect() as db:
            since = db.execute("SELECT since FROM ledger").fetchone()
            return {
                "since": since[0] if since else None,
                "comparison": _totals(db.execute(SELECT.format("project_id = ?"), (project_id,))),
                "today": _totals(db.execute(SELECT.format("at >= ?"), (_start_of_today(),))),
                "month": _totals(db.execute(SELECT.format("at >= ?"), (_start_of_month(),))),
            }

    def start_run(self, run: RunStart) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?, ?, ?, NULL, 'running', NULL, ?)",
                (run.run_id, run.project_id, run.started_at, json.dumps(run.settings)),
            )

    def finish_run(self, run_id: str, ended_at: str, status: str, seconds: float) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE runs SET ended_at = ?, status = ?, seconds = ? WHERE run_id = ?",
                (ended_at, status, seconds, run_id),
            )

    def runs(self, project_id: str) -> dict:
        """The latest runs of one comparison, newest first, and the calls outside of runs."""
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            runs = db.execute(
                "SELECT * FROM runs WHERE project_id = ? ORDER BY started_at DESC LIMIT ?",
                (project_id, RUN_LIMIT),
            ).fetchall()
            calls = defaultdict(list)
            for row in db.execute("SELECT * FROM calls WHERE project_id = ?", (project_id,)):
                calls[row["run_id"]].append(row)
        return {
            "runs": [
                {
                    **{key: run[key] for key in ("run_id", "started_at", "status", "seconds")},
                    "settings": json.loads(run["settings"]),
                    **_sums(calls[run["run_id"]]),
                    "steps": _steps(calls[run["run_id"]]),
                }
                for run in runs
            ],
            "outside": _steps(calls[None]),
        }
