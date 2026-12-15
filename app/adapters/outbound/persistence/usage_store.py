"""Local ledger of the token usage Copilot reports; numbers only, no contents."""

import sqlite3
from contextlib import contextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime, time

from app.domain.models import now
from app.domain.token_usage import UsageEntry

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
}
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS calls ({", ".join(f"{name} {kind}" for name, kind in COLUMNS.items())});
CREATE INDEX IF NOT EXISTS calls_project ON calls(project_id);
CREATE INDEX IF NOT EXISTS calls_time ON calls(at);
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


class UsageStore:
    def __init__(self, directory):
        self.database = directory / "copilot-usage.sqlite3"
        # A broken ledger must not stop the application; reading reports it instead.
        with suppress(sqlite3.Error), self._connect():
            pass

    @contextmanager
    def _connect(self):
        # Short timeout: entries are written while an answer is being received.
        db = sqlite3.connect(self.database, timeout=2)
        try:
            db.execute("PRAGMA synchronous=NORMAL")
            with db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ledger'").fetchone():
                    db.execute("PRAGMA journal_mode=WAL")
                    db.executescript(SCHEMA)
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
