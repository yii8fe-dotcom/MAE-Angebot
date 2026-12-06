"""One bounded background writer for the existing per-project JSONL diagnostics."""

import json
import queue
import sys
import threading
import time
from collections import Counter, deque

_queue = queue.Queue(maxsize=512)
_thread = None
_lock = threading.Lock()


def submit(callback):
    """Never wait for disk or queue capacity in a provider callback."""
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_work, name="mae-diagnostic-writer", daemon=True)
            _thread.start()
    try:
        _queue.put_nowait(callback)
        return True
    except queue.Full:
        return False


def _work():
    while True:
        callback = _queue.get()
        try:
            callback()
        except Exception:  # noqa: BLE001,S110 — diagnostic failures never escape to application
            pass
        finally:
            _queue.task_done()


def flush(timeout=2):
    """Bounded export barrier, deliberately never used by the processing path."""
    # A batch may schedule its successor behind a FIFO barrier. Wait for all work,
    # including successors, without adding an event to an already congested queue.
    deadline = time.monotonic() + timeout
    with _queue.all_tasks_done:
        while _queue.unfinished_tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _queue.all_tasks_done.wait(remaining)
    return True


def _count(counter, key, amount=1):
    counter[key if key in counter or len(counter) < 96 else "other"] += amount


def _size(value):
    """Bound retained sanitized payload memory, without serializing on SDK callbacks."""
    if isinstance(value, dict):
        return sys.getsizeof(value) + sum(_size(k) + _size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sys.getsizeof(value) + sum(_size(v) for v in value)
    return sys.getsizeof(value)


class EventBuffer:
    """One scheduled batch per run; routine pressure cannot consume error reserves.

    Priorities: final records, source failures/cancellation, call/job boundaries,
    routine details. Limits bound both object count and retained sanitized bytes.
    The existing single writer remains the only owner of file operations.
    """

    CAPACITIES = (4, 60, 192, 256)
    MAX_BYTES = 2 * 1024 * 1024
    BATCH_SIZE = 128

    def __init__(self, persist, issue):
        self.persist, self.issue = persist, issue
        self.lock = threading.Lock()
        self.lanes = [deque() for _ in self.CAPACITIES]
        self.bytes = 0
        self.scheduled = False
        self.high_watermark = 0
        self.high_watermark_bytes = 0
        self.dropped = Counter()
        self.coalesced = Counter()
        self.critical_dropped = Counter()
        self.overload_periods = 0
        self.overload_started = None
        self.overload_seconds = 0.0
        self.first_overload_elapsed = None
        self.last_overload_elapsed = None

    def _omit(self, item, priority, *, coalesced=False):
        _count(self.coalesced if coalesced else self.dropped, item["event"])
        if priority <= 1:
            _count(self.critical_dropped, item["event"])
        if self.overload_started is None:
            self.overload_started = time.monotonic()
            self.overload_periods += 1
        elapsed = item.get("elapsed_seconds")
        if self.first_overload_elapsed is None:
            self.first_overload_elapsed = elapsed
        self.last_overload_elapsed = elapsed
        self.issue("diagnostic_details_coalesced" if coalesced else "diagnostic_queue_full")

    def append(self, item, priority=3):
        size = _size(item)
        with self.lock:
            if item["event"] == "diagnostic.health":
                # A checkpoint is cumulative. Only its newest pending version
                # is useful; monitoring must not evict actual call completions.
                for prior in self.lanes[priority]:
                    if prior[0]["event"] == "diagnostic.health":
                        self.lanes[priority].remove(prior)
                        self.bytes -= prior[1]
                        _count(self.coalesced, "diagnostic.health")
                        self.issue("diagnostic_details_coalesced")
                        break
            # Reserved bytes and slots also protect source errors from a long
            # stream of ordinary successful call completions.
            limit = self.MAX_BYTES - (256 * 1024 if priority >= 2 else 32 * 1024 if priority else 0)
            lane = self.lanes[priority]
            if len(lane) >= self.CAPACITIES[priority] or self.bytes + size > limit:
                self._omit(item, priority, coalesced=priority == 3)
                return False
            lane.append((item, size))
            self.bytes += size
            self.high_watermark = max(self.high_watermark, sum(map(len, self.lanes)))
            self.high_watermark_bytes = max(self.high_watermark_bytes, self.bytes)
            if not self.scheduled:
                self.scheduled = True
                if not submit(self._drain):
                    self.scheduled = False
                    lane.pop()
                    self.bytes -= size
                    self._omit(item, priority)
                    return False
        return True

    def _drain(self):
        with self.lock:
            pending = sorted(
                [
                    (item, size, priority)
                    for priority, lane in enumerate(self.lanes)
                    for item, size in lane
                ],
                key=lambda entry: entry[0]["event_seq"],
            )[: self.BATCH_SIZE]
            for _, size, priority in pending:
                self.lanes[priority].popleft()
                self.bytes -= size
            if self.overload_started is not None and sum(map(len, self.lanes)) < 128:
                self.overload_seconds += time.monotonic() - self.overload_started
                self.overload_started = None
        try:
            self.persist([item for item, _, _ in pending])
        finally:
            with self.lock:
                if any(self.lanes):
                    if not submit(self._drain):
                        # This only concerns the global scheduler (one pending
                        # callback per run), not a burst of events in one run.
                        for priority, lane in enumerate(self.lanes):
                            while lane:
                                item, size = lane.popleft()
                                self.bytes -= size
                                self._omit(item, priority)
                        self.scheduled = False
                else:
                    self.scheduled = False

    def snapshot(self):
        with self.lock:
            return {
                "capacity": sum(self.CAPACITIES),
                "capacity_by_priority": list(self.CAPACITIES),
                "max_buffer_bytes": self.MAX_BYTES,
                "buffered_events": sum(map(len, self.lanes)),
                "buffered_bytes": self.bytes,
                "high_watermark": self.high_watermark,
                "high_watermark_bytes": self.high_watermark_bytes,
                "dropped_by_type": dict(self.dropped),
                "coalesced_by_type": dict(self.coalesced),
                "critical_dropped_by_type": dict(self.critical_dropped),
                "overload_periods": self.overload_periods,
                "overload_seconds": round(
                    self.overload_seconds
                    + (
                        time.monotonic() - self.overload_started
                        if self.overload_started is not None
                        else 0
                    ),
                    6,
                ),
                "overload_active": self.overload_started is not None,
                "first_overload_elapsed_seconds": self.first_overload_elapsed,
                "last_overload_elapsed_seconds": self.last_overload_elapsed,
            }


def read_events(path, limit):
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    events, malformed = [], False
    for line in raw[:limit].splitlines():
        try:
            item = json.loads(line)
            if isinstance(item, dict) and item.get("schema_version") in (1, 2, 3):
                events.append(item)
            else:
                malformed = True
        except (ValueError, UnicodeError):
            malformed = True
    return events, malformed or len(raw) > limit


def encoded_event(item):
    return (json.dumps(item, ensure_ascii=True, separators=(",", ":")) + "\n").encode()


def retain_recent_events(events, byte_limit, priority):
    """Choose a bounded causal tail from one bounded file plus one writer batch.

    This runs only on the existing writer, never on a provider callback. Critical
    evidence precedes recent details; active/failed calls retain their boundaries.
    Context indexes are capped independently of the run's lifetime job count.
    """
    entries = [(item, len(encoded_event(item))) for item in events]
    selected, used = set(), 0

    def keep(index, limit=byte_limit):
        nonlocal used
        if index not in selected and used + entries[index][1] <= limit:
            selected.add(index)
            used += entries[index][1]

    # Always try the final status and original run identity before other records.
    essential = {
        "run.start",
        "run.end",
        "run.error",
        "run.result",
        "failure.first_observed",
        "pool.failed",
    }
    critical = [i for i, (item, _) in enumerate(entries) if priority(item) <= 1]
    for i in reversed(critical):
        if entries[i][0]["event"] in essential:
            keep(i)
    if critical:
        keep(critical[0])
        first_error = next((i for i in critical if entries[i][0].get("error")), None)
        if first_error is not None:
            keep(first_error)
    for i in reversed(critical):
        keep(i, max(used, byte_limit // 2))

    active_jobs, active_operations = {}, {}
    context_limit_hits = 0
    for i, (item, _) in enumerate(entries):
        event, job, operation = (
            item["event"],
            item.get("job_execution_id"),
            item.get("operation_id"),
        )
        if event == "job.start" and job:
            if len(active_jobs) < 128:
                active_jobs[job] = i
            else:
                context_limit_hits += 1
        elif event == "job.end":
            active_jobs.pop(job, None)
        if event == "operation.start" and operation:
            if len(active_operations) < 128:
                active_operations[operation] = i
            else:
                context_limit_hits += 1
        elif event == "operation.end":
            active_operations.pop(operation, None)
    jobs, calls = set(active_jobs), set()
    for i in sorted(selected, reverse=True):
        item = entries[i][0]
        if item.get("job_execution_id") and len(jobs) < 128:
            jobs.add(item["job_execution_id"])
        if item.get("call_id") and len(calls) < 128:
            calls.add(item["call_id"])
    latest_call = {}
    for item, _ in entries:
        if item.get("job_execution_id") in jobs and item.get("call_id"):
            latest_call[item["job_execution_id"]] = item["call_id"]
    calls.update(latest_call.values())
    context = set(active_jobs.values()) | set(active_operations.values())
    for i, (item, _) in enumerate(entries):
        if (
            item.get("call_id") in calls
            and item.get("operation") in ("structured.call", "vision.call", "send_and_wait")
            and item["event"] in ("operation.start", "operation.end")
        ) or (
            item.get("job_execution_id") in jobs
            and item["event"]
            in ("job.start", "job.lifecycle", "job.end", "job.completed", "job.skipped")
        ):
            context.add(i)
    for i in sorted(context, reverse=True):
        keep(i, max(used, byte_limit * 3 // 4))
    # Newest details get the remaining space. Event order on disk remains causal.
    for i in reversed(range(len(entries))):
        keep(i)
    retained = [item for i, (item, _) in enumerate(entries) if i in selected]
    omitted = Counter(item["event"] for i, (item, _) in enumerate(entries) if i not in selected)
    critical_omitted = Counter(
        item["event"]
        for i, (item, _) in enumerate(entries)
        if i not in selected and priority(item) <= 1
    )
    return (
        retained,
        omitted,
        critical_omitted,
        {
            "context_limit_hits": context_limit_hits,
            "context_events_not_retained": len(context - selected),
            "max_active_contexts": 128,
        },
    )


def replace_events(path, events, byte_limit):
    """Crash-safe single-file rotation; temporary disk use is at most one extra cap."""
    raw = b"".join(encoded_event(item) for item in events)
    if len(raw) > byte_limit:
        raise ValueError("Diagnostic compacted file exceeds its bound")
    pending = path.with_suffix(".pending")
    try:
        with pending.open("wb") as target:
            target.write(raw)
            target.flush()
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return len(raw)


def rotate(folder, active_paths, max_runs, max_bytes):
    """Keep bounded detailed runs and explicitly account for deleted history."""
    files = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    total = 0
    removed = 0
    removed_bytes = 0
    for index, path in enumerate(files):
        size = path.stat().st_size
        if (index >= max_runs or total + size > max_bytes) and path not in active_paths:
            from app.infrastructure.diagnostics.diagnostic_summary import (
                compact_summary,
                summarize_run,
            )

            # Also preserve runs that crashed before they could write run.end.
            events, malformed = read_events(path, 5 * 1024 * 1024)
            if events:
                retain_summary(folder, compact_summary(summarize_run(events, malformed=malformed)))
            path.unlink()
            removed += 1
            removed_bytes += size
        else:
            total += size
    if removed:
        target = folder / "retention.json"
        previous = read_json(target, {})
        previous["detail_runs_removed"] = previous.get("detail_runs_removed", 0) + removed
        previous["detail_bytes_removed"] = previous.get("detail_bytes_removed", 0) + removed_bytes
        previous["last_rotation_unix"] = time.time()
        atomic_json(target, previous)


def read_json(path, default):
    try:
        if path.stat().st_size > 3 * 1024 * 1024:
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def atomic_json(path, value):
    temporary = path.with_suffix(".pending")
    temporary.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
    temporary.replace(path)


def retain_summary(folder, summary, max_history=500, max_bytes=2 * 1024 * 1024):
    target = folder / "history.json"
    history = read_json(target, {"runs": [], "discarded_summaries": 0})
    rows = [r for r in history.get("runs", []) if r.get("execution_id") != summary["execution_id"]]
    rows.append(summary)
    rows.sort(key=lambda r: r.get("started_at") or "")
    dropped = max(0, len(rows) - max_history)
    rows = rows[-max_history:]
    while rows and len(json.dumps(rows).encode()) > max_bytes:
        rows.pop(0)
        dropped += 1
    atomic_json(
        target,
        {"runs": rows, "discarded_summaries": history.get("discarded_summaries", 0) + dropped},
    )
