"""Bounded local timing/error evidence without prompts, documents or credentials.

Diagnostics are best effort: failures here must never change an analysis outcome.
Proxy configuration is only a snapshot; it does not prove which route a request used.
"""

# Diagnostics deliberately swallow their own failures; logging those exceptions could
# disclose the very messages and credentials this boundary is meant to exclude.
# ruff: noqa: BLE001, S110

import asyncio
import contextvars
import hashlib
import json
import math
import os
import platform
import re
import threading
import time
import weakref
from collections import Counter
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from app.infrastructure.diagnostics import diagnostic_storage as storage
from app.infrastructure.diagnostics.diagnostic_runtime import application_build_identity
from app.infrastructure.diagnostics.diagnostic_summary import (
    OBSERVABILITY,
    compact_summary,
    summarize_run,
)
from app.infrastructure.diagnostics.diagnostic_transport import (
    empty_transport,
    summarize_transports,
)
from app.infrastructure.release import release_version

SCHEMA_VERSION = 3
MAX_RUNS = 20
MAX_RUN_BYTES = 5 * 1024 * 1024
MAX_PROJECT_BYTES = 32 * 1024 * 1024
_TERMINAL_RESERVE = 32 * 1024
_current_run = contextvars.ContextVar("diagnostic_run", default=None)
_current_operation = contextvars.ContextVar("diagnostic_operation", default=None)
_current_metadata = contextvars.ContextVar("diagnostic_metadata", default=None)
# (active, observe) of the live progress view. It registers itself through set_live_view,
# so diagnostics never imports the view and the view's dependencies.
_live_view = None
_task_cancellations = weakref.WeakKeyDictionary()
_task_parents = weakref.WeakKeyDictionary()
_task_contexts = weakref.WeakKeyDictionary()
_task_runs = weakref.WeakKeyDictionary()
_issues = {}
_issues_lock = threading.Lock()
_active_paths = set()
_NUMERIC_FIELDS = {
    "response_chars",
    "fenced_blocks",
    "leading_chars",
    "trailing_chars",
    "json_values",
    "json_error_permille",
    "requested_input_tokens",
    "requested_output_tokens",
    "effective_input_tokens",
    "effective_output_tokens",
    "context_tokens",
    "context_reserve_tokens",
    "provider_input_tokens",
    "provider_output_tokens",
    "page",
    "page_number",
    "page_count",
    "attempt",
    "retry_attempt",
    "max_attempts",
    "timeout_seconds",
    "delay_seconds",
    "duration_seconds",
    "runtime_seconds",
    "input_bytes",
    "image_bytes",
    "output_bytes",
    "bytes",
    "count",
    "text_concurrency",
    "document_count",
    "job_count",
    "input_tokens",
    "output_tokens",
    "job_attempt",
    "prior_attempts",
    "wait_seconds",
    "pool_item_index",
    "item_count",
    "session_count",
    "active_seconds",
    "queue_seconds",
    "cancellation_count",
    "completed_count",
    "failed_count",
    "not_started_count",
    "omitted_error_count",
    "reused_job_count",
    "response_bytes",
}
_TEXT_FIELDS = {
    "match_level",
    "response_start",
    "json_error",
    "top_level_keys",
    "output_budget_mode",
    "phase",
    "stage",
    "job_id",
    "document_id",
    "model",
    "reasoning_effort",
    "context_tier",
    "status",
    "kind",
    "reader_model",
    "reader_reasoning_effort",
    "reader_context_tier",
    "provider_error_category",
    "operation_id",
    "parent_operation_id",
    "run_id",
    "job_execution_id",
    "pool_id",
    "queue_kind",
    "disposition",
    "source",
    "candidate_source",
    "attribution",
    "cause_error_id",
    "error_id",
    "phase_origin",
    "timeout_source",
    "timeout_scope",
    "retry_source",
    "call_id",
    "session_id",
    "parent_job_id",
    "failure_origin",
    "last_call_id",
    "last_operation_id",
    "trigger_call_id",
    "trigger_operation_id",
    "trigger_job_id",
    "trigger_job_execution_id",
    "cancellation_request_id",
    "source_scope",
    "stop_reason",
    "capture_id",
    "reason",
}
_STATUSES = {
    "completed",
    "completed_with_warnings",
    "failed",
    "cancelled",
    "paused",
    "running",
    "interrupted",
}
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.:/-]{1,160}\Z")
_SDK_EVENTS = {
    "session.start",
    "session.resume",
    "session.idle",
    "session.error",
    "session.shutdown",
    "session.info",
    "session.warning",
    "session.model_change",
    "session.usage_info",
    "session.compaction_start",
    "session.compaction_complete",
    "session.truncation",
    "assistant.turn_start",
    "assistant.turn_end",
    "assistant.turn_retry",
    "model.call_start",
    "model.call_failure",
    "model.call_finished",
    "assistant.message",
    "assistant.message_delta",
    "assistant.reasoning",
    "assistant.reasoning_delta",
    "assistant.usage",
    "assistant.intent",
    "user.message",
    "system.message",
    "tool.execution_start",
    "tool.execution_complete",
    "tool.execution_progress",
}


def _utc():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _safe_name(value, fallback="unknown"):
    return value if isinstance(value, str) and _SAFE_NAME.fullmatch(value) else fallback


def _metadata(values):
    result = {}
    for key, value in values.items():
        if key in _NUMERIC_FIELDS and type(value) in (int, float) and math.isfinite(value):
            result[key] = value
        elif key in _TEXT_FIELDS and value is not None:
            result[key] = _safe_name(value)
        elif key in ("cause_error_ids", "origin_error_ids") and isinstance(value, (list, tuple)):
            result[key] = [_safe_name(v) for v in value[:16]]
    for key in ("error", "exception"):
        if isinstance(values.get(key), BaseException):
            result["error"] = error_evidence(values[key])
            break
    return result


def error_evidence(error):
    from app.infrastructure.diagnostics.diagnostic_errors import error_evidence as capture

    run = _current_run.get()
    result = capture(error, identify=run.identify if run else None)
    try:
        correlation = getattr(error, "_mae_diagnostic_correlation", None)
    except Exception:
        correlation = None
    if run is not None and correlation == (run.execution_id, "ambiguous_message_no_shared_id"):
        result["source"]["model_failure_correlation"] = "ambiguous_message_no_shared_id"
    if run is not None:
        result.update(_original_error_identity(error))
        result["error_identity_complete"] = getattr(run, "error_identity_complete", True)
        if getattr(run, "unresolved_error_id", None):
            result["unresolved_error_id"] = run.unresolved_error_id
    return result


def original_error_ids(error):
    return _original_error_identity(error)["origin_error_ids"]


def _unresolved_error_identity(run):
    if not getattr(run, "unresolved_error_id", None):
        run.unresolved_error_id = str(uuid4())
    return run.unresolved_error_id


def _original_error_identity(error):
    """Bound origin traversal and expose every lost/ambiguous identity relation.

    The origin ID limit is separate from the detailed exception graph limit. A
    retained subset must never imply that an ExceptionGroup had only 16 causes.
    Cycles have no unambiguous terminal origin and use an explicitly unresolved ID.
    """
    run = _current_run.get()
    if run is None or not isinstance(error, BaseException):
        return {"origin_error_ids": [], "origin_identity_complete": False}
    found, pending, scheduled = {}, [(error, (), 0)], {id(error)}
    omitted, cycles, incomplete = 0, False, False
    while pending:
        current, ancestors, depth = pending.pop()
        try:
            attached = getattr(current, "_mae_diagnostic_origin", None)
            if type(attached) is tuple and len(attached) >= 2 and attached[0] == run.execution_id:
                for value in attached[1][:16]:
                    found[str(UUID(value))] = None
                if len(attached) >= 5:
                    incomplete |= not attached[2]
                    omitted += attached[3]
                    cycles |= attached[4]
                continue
            if isinstance(current, BaseExceptionGroup):
                children = current.exceptions
            else:
                parent = current.__cause__ if current.__cause__ is not None else current.__context__
                children = (
                    (parent,)
                    if parent is not None
                    and not isinstance(current, asyncio.CancelledError)
                    and not isinstance(parent, asyncio.CancelledError)
                    else ()
                )
            if not children:
                found[run.identify(current)] = None
            omitted += max(0, len(children) - 64)
            path = (*ancestors, id(current))
            to_visit = []
            for child in children[:64]:
                if id(child) in path:
                    cycles = incomplete = True
                    omitted += 1
                elif id(child) not in scheduled:
                    if len(scheduled) >= 64 or depth >= 8:
                        omitted += 1
                    else:
                        scheduled.add(id(child))
                        to_visit.append((child, path, depth + 1))
            pending.extend(reversed(to_visit))
        except Exception:
            incomplete = True
            omitted += 1
    omitted += max(0, len(found) - 16)
    complete = not incomplete and not omitted
    result = {
        "origin_error_ids": list(found)[:16] or [_unresolved_error_identity(run)],
        "origin_identity_complete": complete,
        "origin_identity_omitted_relations": omitted,
    }
    if not complete:
        result["origin_identity_limits"] = {"max_ids": 16, "max_nodes": 64, "max_depth": 8}
    if cycles:
        result["origin_identity_cycle_detected"] = True
    return result


def link_failure(wrapper, original, *, omitted_relations=0):
    """Attach only bounded safe IDs; public errors and exception chaining stay unchanged."""
    try:
        run = _current_run.get()
        if run is not None and wrapper is not original:
            identity = _original_error_identity(original)
            if omitted_relations:
                identity["origin_identity_complete"] = False
                identity["origin_identity_omitted_relations"] = (
                    identity.get("origin_identity_omitted_relations", 0) + omitted_relations
                )
            wrapper._mae_diagnostic_origin = (
                run.execution_id,
                tuple(identity["origin_error_ids"]),
                identity["origin_identity_complete"],
                identity.get("origin_identity_omitted_relations", 0),
                identity.get("origin_identity_cycle_detected", False),
            )
            if getattr(original, "_mae_diagnostic_correlation", None) == (
                run.execution_id,
                "ambiguous_message_no_shared_id",
            ):
                wrapper._mae_diagnostic_correlation = (
                    run.execution_id,
                    "ambiguous_message_no_shared_id",
                )
    except Exception:
        pass
    return wrapper


@contextmanager
def preserve_failure(original):
    """Keep a failure reference if existing cleanup raises or is cancelled."""
    try:
        yield
    except BaseException as error:
        if original is not None:
            link_failure(error, original)
        raise


def _deadline_cancellation(error, enforcing_layer):
    """Recognize an observed Python 3.13 wait_for expiry, never its message alone.

    Only the nearest wait_for frame may establish this operation's deadline. A
    provider's nested timeout has intervening provider frames and is not attributed
    to the outer application's configured limit. SDK wrapping is followed only
    when the expiring wait_for is called directly by CopilotSession.send_and_wait.
    No traceback locals or third-party payloads are read or retained.
    """
    current, visited = error, set()
    while isinstance(current, TimeoutError) and id(current) not in visited and len(visited) < 8:
        visited.add(id(current))
        frames, tb = [], current.__traceback__
        while tb is not None and len(frames) < 64:
            frames.append((tb.tb_frame.f_globals.get("__name__"), tb.tb_frame.f_code.co_name))
            tb = tb.tb_next
        if isinstance(current.__cause__, asyncio.CancelledError):
            for index, frame in enumerate(frames):
                if frame != ("asyncio.tasks", "wait_for"):
                    continue
                expired = frames[index + 1 : index + 2] == [("asyncio.timeouts", "__aexit__")]
                sdk_wait = index > 0 and frames[index - 1] == ("copilot.session", "send_and_wait")
                if expired and (
                    enforcing_layer == "application_asyncio.wait_for"
                    or enforcing_layer == "sdk.send_and_wait"
                    and sdk_wait
                ):
                    return current.__cause__
                break
        if enforcing_layer != "sdk.send_and_wait":
            break
        current = current.__cause__ or current.__context__
    return None


def _network_snapshot():
    proxies = {}
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        value = os.environ.get(name, "")
        item = {"present": bool(value)}
        if value:
            try:
                parsed = urlsplit(value if "://" in value else "http://" + value)
                item["protocol"] = (
                    parsed.scheme
                    if parsed.scheme in ("http", "https", "socks4", "socks5", "socks5h")
                    else "other"
                )
                item["authentication_present"] = parsed.username is not None
            except ValueError:
                item["parseable"] = False
        proxies[name] = item
    return {
        "proxy_environment": proxies,
        "no_proxy_present": bool(os.environ.get("NO_PROXY") or os.environ.get("no_proxy")),
        "certificate_environment": {
            name: bool(os.environ.get(name))
            for name in (
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "REQUESTS_CA_BUNDLE",
                "CURL_CA_BUNDLE",
                "NODE_EXTRA_CA_CERTS",
            )
        },
        "proxy_usage": "not_verified",
        "windows_proxy": _windows_proxy_snapshot(),
    }


def _windows_proxy_snapshot():
    if platform.system() != "Windows":
        return {"status": "not_applicable"}
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:

            def configured(name):
                try:
                    return bool(winreg.QueryValueEx(key, name)[0])
                except FileNotFoundError:
                    # Effective detection/PAC can be supplied elsewhere (e.g. policy).
                    # Missing values therefore do not establish a disabled setting.
                    return None

            return {
                "status": "available",
                "manual_proxy_enabled": configured("ProxyEnable"),
                "pac_configured": configured("AutoConfigURL"),
                "automatic_detection_enabled": configured("AutoDetect"),
            }
    except (ImportError, OSError):
        return {"status": "unavailable"}


def _project_path(directory, project_id):
    # Project IDs in the application are UUIDs; refuse traversal and arbitrary paths.
    return Path(directory) / "diagnostics" / str(UUID(str(project_id)))


def _issue(directory, project_id, code):
    try:
        with _issues_lock:
            key = (str(Path(directory).absolute()), str(project_id))
            _issues.setdefault(key, set()).add(code)
            if len(_issues) > 100:
                _issues.pop(next(iter(_issues)))
    except Exception:
        pass


def _prune(folder):
    storage.rotate(folder, _active_paths, MAX_RUNS, MAX_PROJECT_BYTES)


def _event_priority(item, terminal=False):
    name = item["event"]
    if name == "run.end":
        return 0
    if (
        name
        in (
            "run.start",
            "run.result",
            "run.error",
            "failure.first_observed",
            "pool.failed",
            "validation.capture",
        )
        or "error" in name
        or "failure" in name
        or "cancellation" in name
        or name.endswith("cancelled")
        or (name == "operation.end" and item.get("status") in ("failed", "cancelled"))
    ):
        return 1
    if name in ("job.lifecycle", "job.end"):
        return 3 if item.get("disposition") == "cache_reused" else 2
    if terminal or name in (
        "operation.start",
        "operation.end",
        "job.completed",
        "job.skipped",
        "diagnostic.health",
        "pipeline.stage_completed",
        "retry.scheduled",
    ):
        return 2
    return 3


class RunDiagnostics:
    def __init__(self, directory, project_id, run_id, metadata):
        self.directory, self.project_id = directory, str(project_id)
        self.run_id = _safe_name(str(run_id))
        self.execution_id = str(uuid4())
        self.started = time.monotonic()
        self.path = None
        self.bytes_written = 0
        self.dropped = 0
        self.truncated = False
        self.status = "completed"
        self.lock = threading.RLock()
        self.state_lock = threading.RLock()
        self.event_seq = 0
        self.last_health = self.started
        self.last_health_seq = 0
        self.persisted_events = Counter()
        self.file_dropped = Counter()
        self.file_critical_dropped = Counter()
        self.file_compactions = 0
        self.file_context_limit_hits = 0
        self.file_context_events_not_retained = 0
        self.write_unconfirmed = Counter()
        self.write_recovery_separator = False
        from app.infrastructure.diagnostics.diagnostic_summary import SummaryAccumulator
        from app.infrastructure.diagnostics.diagnostic_transport import SDKTrace

        self.summary_counters = SummaryAccumulator()
        self.transport_reports = {}
        self._sdk_trace = SDKTrace(started=self.started)
        self.buffer = storage.EventBuffer(self._persist_batch, self._buffer_issue)
        self.categories = Counter()
        self.identities = {}
        self.active_jobs = {}
        self.first_failure = None
        self.monitor = None
        self.session_count = 0
        self.pending_sessions = set()
        self.stop_incomplete = False
        try:
            folder = _project_path(directory, project_id)
            self.path = folder / (self.execution_id + ".jsonl")
            with _issues_lock:
                _active_paths.add(self.path)
            self._write(
                "run.start",
                {
                    **_metadata(metadata),
                    "network": _network_snapshot(),
                    "runtime": {
                        "python": platform.python_version(),
                        "platform": platform.system(),
                        "sdk_version": "see_runtime_identity",
                        "app_version": "0.1.0",
                        "release_version": release_version(),
                        "application_build": application_build_identity(),
                        "application_process_id": os.getpid(),
                    },
                    "observability": OBSERVABILITY,
                    "sdk_trace": self._sdk_trace.snapshot(),
                    "retry_policy": {
                        "application": {
                            "source": "app.application.analysis.tasks.structured_tasks.StructuredTaskRunner",
                            "scope": "one_job_execution",
                            "max_attempts": 3,
                            "condition": "transient_error_predicate",
                            "delay_source": "retry_delay_retry_after_or_exponential",
                            "cooldown_scope": "shared_by_runner",
                        },
                        "vision": {
                            "source": "app.application.ingestion.vision_reader",
                            "max_attempts": 1,
                        },
                        "sdk_transport": {
                            "attempts": None,
                            "backoff": None,
                            "visibility": "not_exposed",
                        },
                    },
                    "policy": {
                        "max_detail_runs": MAX_RUNS,
                        "max_run_bytes": MAX_RUN_BYTES,
                        "max_project_detail_bytes": MAX_PROJECT_BYTES,
                        "max_compact_runs": 500,
                        "max_compact_bytes": 2 * 1024 * 1024,
                        "writer_queue_capacity": sum(storage.EventBuffer.CAPACITIES),
                        "writer_batch_size": storage.EventBuffer.BATCH_SIZE,
                        "writer_max_buffer_bytes": storage.EventBuffer.MAX_BYTES,
                        "summary_counter_basis": "events_observed_before_detail_queue",
                        "file_retention": "critical_evidence_and_recent_causal_tail",
                        "file_compaction_max_temporary_bytes": MAX_RUN_BYTES,
                    },
                },
            )
            from app.infrastructure.diagnostics.diagnostic_runtime import RuntimeMonitor

            self.monitor = RuntimeMonitor(self.runtime_event)
            self.monitor.start()
        except Exception:
            _issue(directory, project_id, "diagnostic_write_failed")

    def _write(self, event, metadata, *, terminal=False, final=False):
        # Payloads have already crossed a strict sanitizing boundary. No filesystem
        # work, waits or per-token serialization happen in an SDK callback.
        try:
            with self.state_lock:
                item = self._item(event, metadata)
                self.summary_counters.observe(item)
                if "transport_report" in item:
                    self.transport_reports[item["transport_client_id"]] = item["transport_report"]
                for category in item.get("error", {}).get("categories", []):
                    storage._count(self.categories, category)
                if final:
                    if self.transport_reports:
                        item["transport"] = summarize_transports(self.transport_reports.values())
                    item["summary_counters"] = self.summary_counters.snapshot()
                    item["sdk_trace"] = self._sdk_trace.snapshot()
                accepted = self.buffer.append(item, _event_priority(item, terminal))
                if not accepted and final:
                    with _issues_lock:
                        _active_paths.discard(self.path)
                    _issue(self.directory, self.project_id, "terminal_record_not_persisted")
                instant = time.monotonic()
                if not final and (
                    self.event_seq - self.last_health_seq >= 1000
                    or instant - self.last_health >= 10
                ):
                    self.last_health, self.last_health_seq = instant, self.event_seq
                    health = self._item(
                        "diagnostic.health",
                        {
                            "summary_counters": self.summary_counters.snapshot(),
                            "queue": self._queue_snapshot(),
                        },
                    )
                    self.buffer.append(health, 2)
        except Exception:
            _issue(self.directory, self.project_id, "diagnostic_write_failed")

    def _item(self, event, metadata):
        self.event_seq += 1
        return {
            "schema_version": SCHEMA_VERSION,
            "timestamp": _utc(),
            "elapsed_seconds": round(time.monotonic() - self.started, 6),
            "execution_id": self.execution_id,
            "run_id": self.run_id,
            "event": _safe_name(event),
            **metadata,
            "event_seq": self.event_seq,
        }

    def _buffer_issue(self, code):
        self.truncated = True
        _issue(self.directory, self.project_id, code)

    def _queue_snapshot(self):
        value = self.buffer.snapshot()
        combined = Counter(value["dropped_by_type"])
        combined.update(self.file_dropped)
        value["dropped_by_type"] = dict(combined)
        value["file_dropped_by_type"] = dict(self.file_dropped)
        value["write_unconfirmed_by_type"] = dict(self.write_unconfirmed)
        value["write_failure_count_basis"] = "unconfirmed_batch_events_may_include_partial_writes"
        critical = Counter(value["critical_dropped_by_type"])
        critical.update(self.file_critical_dropped)
        value["critical_dropped_by_type"] = dict(critical)
        value["persisted_events_by_type"] = dict(self.persisted_events)
        value["file_retention"] = {
            "policy": "critical_evidence_and_recent_causal_tail",
            "compactions": self.file_compactions,
            "context_limit_hits": self.file_context_limit_hits,
            "context_events_not_retained": self.file_context_events_not_retained,
            "max_active_contexts": 128,
            "max_file_bytes": MAX_RUN_BYTES,
            "max_temporary_file_bytes": MAX_RUN_BYTES,
        }
        self.dropped = sum(combined.values())
        self.truncated |= bool(self.dropped or value["coalesced_by_type"])
        return value

    def _persist_compacted(self, items):
        previous, malformed = (
            storage.read_events(self.path, MAX_RUN_BYTES) if self.path.exists() else ([], False)
        )
        reserve = min(_TERMINAL_RESERVE, MAX_RUN_BYTES // 4)
        # Leave substantial space between rotations; never rewrite once per event.
        final = any(item["event"] == "run.end" for item in items)
        headroom = 0 if final else min(1024 * 1024, MAX_RUN_BYTES // 4)
        retained, omitted, critical, context = storage.retain_recent_events(
            [*previous, *items], MAX_RUN_BYTES - reserve - headroom, _event_priority
        )
        persisted = Counter(item["event"] for item in retained)
        health = self._queue_snapshot()
        health["dropped_by_type"] = dict(Counter(health["dropped_by_type"]) + omitted)
        health["file_dropped_by_type"] = dict(self.file_dropped + omitted)
        health["critical_dropped_by_type"] = dict(
            Counter(health["critical_dropped_by_type"]) + critical
        )
        health["persisted_events_by_type"] = dict(persisted)
        health["file_retention"].update(
            compactions=self.file_compactions + 1,
            context_limit_hits=self.file_context_limit_hits + context["context_limit_hits"],
            context_events_not_retained=self.file_context_events_not_retained
            + context["context_events_not_retained"],
        )
        for item in retained:
            if item["event"] == "run.end":
                item.update(
                    truncated=self.truncated or bool(omitted) or malformed,
                    dropped_events=sum(health["dropped_by_type"].values()),
                    error_categories=dict(self.categories),
                    queue=health,
                )
        size = storage.replace_events(self.path, retained, MAX_RUN_BYTES)
        # Publish retention accounting only after the atomic replacement succeeds.
        self.bytes_written = size
        self.persisted_events = persisted
        for name, count in omitted.items():
            storage._count(self.file_dropped, name, count)
        for name, count in critical.items():
            storage._count(self.file_critical_dropped, name, count)
        self.file_compactions += 1
        self.file_context_limit_hits += context["context_limit_hits"]
        self.file_context_events_not_retained += context["context_events_not_retained"]
        self.write_recovery_separator = False
        self.truncated |= bool(omitted) or malformed
        if omitted or malformed:
            _issue(self.directory, self.project_id, "diagnostic_events_truncated")
        if final and not persisted["run.end"]:
            _issue(self.directory, self.project_id, "terminal_record_not_persisted")
        incoming = {item["event_seq"] for item in items}
        return Counter(item["event"] for item in retained if item["event_seq"] in incoming)

    def _persist_batch(self, items):
        final = any(item["event"] == "run.end" for item in items)
        batch_persisted = False
        size_omitted = Counter()
        try:
            with self.lock:
                if self.path is None:
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.write_recovery_separator and self.path.exists():
                    self.bytes_written = self.path.stat().st_size
                reserve = min(_TERMINAL_RESERVE, MAX_RUN_BYTES // 4)
                for item in items:
                    if item["event"] == "run.end":
                        # Account for the actual final payload before choosing
                        # append vs rotation; a type-rich queue may exceed the
                        # ordinary terminal reserve. Rotation refreshes counts.
                        item.update(
                            truncated=self.truncated,
                            dropped_events=self.dropped,
                            error_categories=dict(self.categories),
                            queue=self._queue_snapshot(),
                        )
                # dropped_events_before is added at write time. This allowance
                # prevents a near-limit source error being dropped by that field.
                batch_bytes = sum(len(storage.encoded_event(item)) + 64 for item in items)
                compact = self.bytes_written + batch_bytes > MAX_RUN_BYTES - reserve
                chunks, written = [], Counter()
                pending_bytes = int(self.write_recovery_separator)
                if compact:
                    written = self._persist_compacted(items)
                for item in () if compact else items:
                    priority = _event_priority(item)
                    is_final = item["event"] == "run.end"
                    queue_health = self._queue_snapshot()
                    if is_final:
                        queue_health["persisted_events_by_type"] = dict(
                            self.persisted_events + written + Counter({"run.end": 1})
                        )
                        item.update(
                            truncated=self.truncated,
                            dropped_events=self.dropped,
                            error_categories=dict(self.categories),
                            queue=queue_health,
                        )
                    elif self.dropped:
                        item["dropped_events_before"] = self.dropped
                    raw = (
                        json.dumps(item, ensure_ascii=True, separators=(",", ":")) + "\n"
                    ).encode()
                    reserve = min(_TERMINAL_RESERVE, MAX_RUN_BYTES // 4)
                    limit = MAX_RUN_BYTES if is_final else MAX_RUN_BYTES - reserve
                    if self.bytes_written + pending_bytes + len(raw) > limit:
                        storage._count(self.file_dropped, item["event"])
                        storage._count(size_omitted, item["event"])
                        if priority <= 1:
                            storage._count(self.file_critical_dropped, item["event"])
                        self.truncated = True
                        _issue(self.directory, self.project_id, "diagnostic_events_truncated")
                        if is_final:
                            _issue(self.directory, self.project_id, "terminal_record_not_persisted")
                        continue
                    chunks.append(raw)
                    pending_bytes += len(raw)
                    storage._count(written, item["event"])
                if chunks:
                    with self.path.open("ab") as output:
                        output.write(
                            (b"\n" if self.write_recovery_separator else b"") + b"".join(chunks)
                        )
                    self.bytes_written += pending_bytes
                    self.persisted_events.update(written)
                    self.write_recovery_separator = False
                batch_persisted = True
                if written["run.start"]:
                    _prune(self.path.parent)
                if written["run.end"]:
                    with _issues_lock:
                        _active_paths.discard(self.path)
                    events, malformed = storage.read_events(self.path, MAX_RUN_BYTES)
                    summary = summarize_run(events, malformed=malformed)
                    storage.retain_summary(self.path.parent, compact_summary(summary))
                    _prune(self.path.parent)
        except Exception:
            if not batch_persisted:
                # A failed write may have committed a prefix. These counts mark
                # unconfirmed detail events, never fabricated exact disk loss.
                omitted = Counter(item["event"] for item in items) - size_omitted
                self.file_dropped.update(omitted)
                self.write_unconfirmed.update(omitted)
                critical = Counter(item["event"] for item in items if _event_priority(item) <= 1)
                self.file_critical_dropped.update(critical - size_omitted)
                self.truncated = True
                self.write_recovery_separator = True
            _issue(self.directory, self.project_id, "diagnostic_write_failed")
        finally:
            if final:
                with _issues_lock:
                    _active_paths.discard(self.path)

    def event(self, name, **metadata):
        safe = _metadata({**(_current_metadata.get() or {}), **metadata})
        job = self.active_jobs.get(safe.get("job_execution_id"))
        if job is not None:
            if name == "job.end" and "disposition" in job:
                safe.setdefault("disposition", job["disposition"])
            if name == "job.end" and "status" in job:
                safe.setdefault("status", job["status"])
            for key in (
                "job_attempt",
                "retry_attempt",
                "stage",
                "queue_kind",
                "disposition",
                "status",
            ):
                if key in safe:
                    job[key] = safe[key]
            if name.startswith("job."):
                job["last_event"] = name
        if name in ("run.result", "run.status") and safe.get("status") in _STATUSES:
            self.status = safe["status"]
        operation = _current_operation.get()
        if operation is not None and operation.run is self:
            safe.setdefault("operation_id", operation.id)
            if operation.call_id is not None:
                safe.setdefault("call_id", operation.call_id)
        if name == "run.error" and "error" in safe:
            self.terminal_error_id = safe["error"].get("error_id")
            self.terminal_origin_error_ids = safe["error"].get("origin_error_ids", [])
            self.terminal_origin_identity = {
                key: value
                for key, value in safe["error"].items()
                if key.startswith("origin_identity_")
            }
        if isinstance(metadata.get("error"), asyncio.CancelledError):
            safe["cancellation"] = cancellation_metadata()
        elif name.endswith("cancelled"):
            safe["cancellation"] = {
                key: safe.pop(key)
                for key in (
                    "source",
                    "candidate_source",
                    "attribution",
                    "cause_error_ids",
                    "cause_error_id",
                    "trigger_call_id",
                    "trigger_operation_id",
                    "trigger_job_id",
                    "trigger_job_execution_id",
                    "cancellation_request_id",
                    "source_scope",
                    "cancellation_count",
                )
                if key in safe
            }
        self._write(name, safe)

    def identify(self, error):
        try:
            attached = getattr(error, "_mae_diagnostic_identity", None)
            if attached and attached[0] == self.execution_id:
                return str(UUID(attached[1]))
        except Exception:
            pass
        key = id(error)
        if key in self.identities:
            return self.identities[key][1]
        identifier = None
        op = _current_operation.get()
        # This is the public SDK's exact session.error -> raised Exception bridge.
        # Only the same call and matching message are linked. Identical errors in
        # another concurrent call always retain different identities.
        try:
            message = str(error)
            if type(error) is Exception and message.startswith("Session error: "):
                digest = hashlib.sha256(message[len("Session error: ") :].encode()).hexdigest()
                while op is not None:
                    identifier = getattr(op, "sdk_identities", {}).get(digest)
                    if identifier:
                        if identifier in getattr(op, "sdk_ambiguous_error_ids", ()):
                            error._mae_diagnostic_correlation = (
                                self.execution_id,
                                "ambiguous_message_no_shared_id",
                            )
                        break
                    op = getattr(op, "parent", None)
        except Exception:
            pass
        identifier = identifier or str(uuid4())
        try:
            # UUID metadata lives on the exception; diagnostics retain no traceback.
            # A later run replaces this fixed-size value, so retries cannot grow it.
            error._mae_diagnostic_identity = (self.execution_id, identifier)
        except Exception:
            # Defensive fallback for unusual immutable third-party exceptions.
            if len(self.identities) < 256:
                self.identities[key] = (error, identifier)
            else:
                self.error_identity_complete = False
                _issue(self.directory, self.project_id, "diagnostic_error_identity_incomplete")
                # This is an unresolved bucket, never an independent error ID.
                # Re-observation cannot manufacture new distinct failure counts.
                identifier = _unresolved_error_identity(self)
        return identifier

    def runtime_event(self, name, payload):
        try:
            if (
                name == "runtime.lifecycle"
                and payload.get("runtime", {}).get("phase") == "stop_returned"
            ):
                self.stop_incomplete = bool(payload["runtime"].get("stop_error_count"))
            if name == "resource.sample":
                payload = {
                    **payload,
                    "resources": {
                        **payload.get("resources", {}),
                        "session_count": len(self.pending_sessions),
                        "session_count_basis": "created_without_confirmed_disconnect_or_client_stop",
                    },
                }
            self._write(name, payload)
        except Exception:
            _issue(self.directory, self.project_id, "diagnostic_resource_failed")

    def finish(self, error=None):
        if self.monitor is not None:
            try:
                self.monitor.close()
            except Exception:
                _issue(self.directory, self.project_id, "diagnostic_resource_failed")
        if error is not None:
            self.status = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
        metadata = {
            "status": self.status,
            "truncated": self.truncated,
            "dropped_events": self.dropped,
            "error_categories": dict(self.categories),
        }
        if error is not None:
            evidence = error_evidence(error)
            self._write("run.error", {"error": evidence}, terminal=True)
            metadata["terminal_error_id"] = evidence.get("error_id")
            metadata["origin_error_ids"] = evidence.get("origin_error_ids", [])
            metadata.update(
                {
                    key: value
                    for key, value in evidence.items()
                    if key.startswith("origin_identity_")
                }
            )
        elif getattr(self, "terminal_error_id", None):
            metadata["terminal_error_id"] = self.terminal_error_id
            metadata["origin_error_ids"] = self.terminal_origin_error_ids
            metadata.update(getattr(self, "terminal_origin_identity", {}))
        metadata["error_identity_complete"] = getattr(self, "error_identity_complete", True)
        if getattr(self, "unresolved_error_id", None):
            metadata["unresolved_error_id"] = self.unresolved_error_id
        self._write("run.end", metadata, final=True)
        self.identities.clear()


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@contextmanager
def diagnostic_context(**metadata):
    parent = metadata.pop("_parent_task", None)
    reset_task = metadata.pop("_reset_task_context", False)
    current = _task()
    if current is not None and parent is not None and current is not parent:
        _task_parents[current] = parent
    if current is not None and _current_run.get() is not None:
        _task_runs[current] = _current_run.get()
    token = _current_metadata.set({**(_current_metadata.get() or {}), **_metadata(metadata)})
    if reset_task and current is not None:
        _task_contexts[current] = _metadata(_current_metadata.get())
    try:
        yield
    finally:
        _current_metadata.reset(token)


def task_diagnostic_context(task=None):
    """Last target-owned job/call context, never the cancelling worker's context."""
    return dict(_task_contexts.get(task or _task(), {}))


def mark_cancellation(
    task, source, cause_error_id=None, *, attribution="explicit_cancel_request", **trigger
):
    try:
        if task is None or task.done():
            return
        previous = cancellation_metadata(task)
        if source == "peer_failure" and (
            previous.get("source") in ("user", "shutdown", "timeout", "peer_failure")
            or previous.get("candidate_source") == "peer_failure"
            or task.cancelling()
        ):
            return
        if source == "peer_failure":
            ancestor, visited = _task_parents.get(task), set()
            while ancestor is not None and id(ancestor) not in visited:
                visited.add(id(ancestor))
                if ancestor.cancelling():
                    return
                ancestor = _task_parents.get(ancestor)
        details = {
            "source": source
            if source in ("user", "shutdown", "peer_failure", "timeout")
            else "unknown",
            "attribution": attribution,
            "cancellation_request_id": str(uuid4()),
            **({"cause_error_id": _safe_name(cause_error_id)} if cause_error_id else {}),
            **_metadata(trigger),
        }
        if attribution == "taskgroup_failure_propagation":
            details["source_scope"] = "application_trigger_not_internal_cancel_hook"
        _task_cancellations[task] = {**details, "count_before": task.cancelling()}
        run = _task_runs.get(task)
        if run is not None:
            run._write(
                "cancellation.trigger" if source == "peer_failure" else "cancellation.requested",
                {**task_diagnostic_context(task), "cancellation": details},
                terminal=True,
            )
    except Exception:
        pass


def cancellation_metadata(task=None):
    current = task or _task()
    visited = set()
    count = current.cancelling() if current is not None else None
    candidate = None
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if current in _task_cancellations:
            details = dict(_task_cancellations[current])
            before = details.pop("count_before", 0)
            if details["source"] in ("user", "shutdown", "timeout"):
                return {**details, "cancellation_count": count}
            if candidate is None:
                candidate = {**details, "cancellation_count": count}
                if count is not None and count > before + 1:
                    candidate.update(
                        source="unknown",
                        candidate_source=details["source"],
                        attribution="multiple_cancel_requests_observed",
                    )
        current = _task_parents.get(current)
    if candidate is not None:
        return candidate
    return {
        "source": "unknown",
        "attribution": "no_explicit_cancel_source",
        "cancellation_count": count,
    }


@contextmanager
def job_scope(job_id, job_execution_id, **metadata):
    run = _current_run.get()
    started = time.monotonic()
    with diagnostic_context(job_id=job_id, job_execution_id=job_execution_id, **metadata):
        current = _task()
        if current is not None:
            _task_contexts[current] = _metadata(_current_metadata.get())
        if run is not None:
            run.active_jobs[job_execution_id] = {
                **_metadata(_current_metadata.get()),
                "started": started,
            }
        try:
            record("job.start")
            yield
        finally:
            record("job.end", duration_seconds=time.monotonic() - started)
            if run is not None:
                run.active_jobs.pop(job_execution_id, None)


def _remember_failure(run, identifier, source):
    if run.first_failure is not None:
        return
    run.first_failure = identifier
    instant = time.monotonic()
    run._write(
        "failure.first_observed",
        {
            "error_id": identifier,
            "source": source,
            "active_jobs": [
                {key: value for key, value in job.items() if key != "started"}
                | {"active_seconds": round(instant - job["started"], 6)}
                for job in list(run.active_jobs.values())[:16]
            ],
            "meaning": "first_observed_failure_not_assumed_cause_of_parallel_failures",
        },
    )


def record_failure(error, **metadata):
    try:
        run = _current_run.get()
        if run is None:
            return None
        origins = original_error_ids(error)
        identifier = origins[0]
        source = metadata.get("failure_origin", "unknown")
        if not isinstance(error, asyncio.CancelledError):
            _remember_failure(run, identifier, _safe_name(source))
        record(
            "cancellation.observed"
            if isinstance(error, asyncio.CancelledError)
            else "provider.failure"
            if source == "provider"
            else "failure.observed",
            error=error,
            error_id=identifier,
            origin_error_ids=origins,
            **metadata,
        )
        return identifier
    except Exception:
        return None


def set_live_view(active, observe):
    """Forward recorded events to the live view while ``active()`` is true."""
    global _live_view
    _live_view = (active, observe)


def _live_observe():
    """The live view's observe function while it follows the current run, else None."""
    if _live_view is not None and _live_view[0]():
        return _live_view[1]
    return None


def runtime_event(name, payload):
    """Internal boundary for sanitized runtime and model-transport payloads."""
    if name.startswith("transport.") and (observe := _live_observe()):
        with suppress(Exception):
            observe(name, payload)
    run = _current_run.get()
    if run is not None:
        try:
            run.runtime_event(name, payload)
            if name == "runtime.lifecycle" and run.monitor is not None:
                run.monitor.sample(payload.get("runtime", {}).get("phase", "lifecycle"))
        except Exception:
            pass


@contextmanager
def diagnostic_run(directory, project_id, run_id, **metadata):
    try:
        run = RunDiagnostics(directory, project_id, run_id, metadata)
    except Exception:
        _issue(directory, project_id, "diagnostic_write_failed")
        run = None
    token = _current_run.set(run)
    operation_token = _current_operation.set(None)
    context_token = _current_metadata.set({})
    current = _task()
    previous_task_run = _task_runs.get(current) if current is not None else None
    if current is not None and run is not None:
        _task_runs[current] = run
        _task_contexts[current] = {}
    error = None
    try:
        yield run if run is not None else _NoOperation()
    except BaseException as exc:
        error = exc
        raise
    finally:
        try:
            if run is not None:
                run.finish(error)
        except Exception:
            _issue(directory, project_id, "diagnostic_write_failed")
        _current_operation.reset(operation_token)
        _current_run.reset(token)
        _current_metadata.reset(context_token)
        if current is not None:
            if previous_task_run is None:
                _task_runs.pop(current, None)
            else:
                _task_runs[current] = previous_task_run


class Operation:
    def __init__(self, name, metadata):
        self.run = _current_run.get()
        self.id = str(uuid4())
        self.name = _safe_name(name)
        self.metadata = _metadata({**(_current_metadata.get() or {}), **metadata})
        parent = _current_operation.get()
        self.parent = parent
        self.parent_id = parent.id if parent is not None else None
        self.call_id = (
            self.id
            if name in ("structured.call", "vision.call")
            else getattr(parent, "call_id", None)
        )
        if self.call_id is not None:
            self.metadata["call_id"] = self.call_id
        else:
            self.metadata.pop("call_id", None)
        self.started = time.monotonic()
        self.sdk_counts = Counter()
        self.first_sdk = None
        self.last_sdk = None
        self.sdk_errors = []
        self.sdk_identities = {}
        self.first_content = None
        self.last_content = None
        self.last_relevant = None
        self.last_checkpoint = None

    def event(self, name, **metadata):
        if self.run is not None:
            self.run._write(name, {**self.metadata, **_metadata(metadata), "operation_id": self.id})

    def sdk_snapshot(self):
        from app.infrastructure.diagnostics.diagnostic_transport import SDKTrace

        owner = self.run if self.run is not None else self
        if not hasattr(owner, "_sdk_trace"):
            owner._sdk_trace = SDKTrace(started=owner.started)
        return {
            "event_counts": dict(self.sdk_counts),
            "first_event_seconds": self.first_sdk,
            "last_event_seconds": self.last_sdk,
            "first_content_seconds": self.first_content,
            "last_content_seconds": self.last_content,
            "last_relevant_event_seconds": self.last_relevant,
            "network_attempts": "not_observable",
            "model_diagnostics": owner._sdk_trace.snapshot(),
        }

    def on_sdk_event(self, event):
        # No per-token writes. SDK event names are constrained, payloads are never retained.
        try:
            raw = getattr(event, "type", "unknown")
            name = getattr(raw, "value", raw)
            name = _safe_name(name)
            if name not in _SDK_EVENTS:
                name = "other"
            if len(self.sdk_counts) >= 48 and name not in self.sdk_counts:
                name = "other"
            self.sdk_counts[name] += 1
            elapsed = round(time.monotonic() - self.started, 6)
            if self.first_sdk is None:
                self.first_sdk = elapsed
                self.event("sdk.first_event", kind=name)
            self.last_sdk = elapsed
            data = getattr(event, "data", None)
            if name in ("assistant.message", "assistant.message_delta"):
                # Presence is enough. Never format, hash or retain response contents.
                content = getattr(data, "delta_content", None) or getattr(data, "content", None)
                if isinstance(content, str) and content:
                    if self.first_content is None:
                        self.first_content = elapsed
                        self.event("sdk.first_content", kind=name)
                    self.last_content = elapsed
                    self.last_relevant = elapsed
            if name in (
                "session.error",
                "session.idle",
                "assistant.turn_start",
                "assistant.turn_end",
                "assistant.turn_retry",
            ):
                self.last_relevant = elapsed
            if self.run is not None and (
                self.last_checkpoint is None or elapsed - self.last_checkpoint >= 30
            ):
                self.last_checkpoint = elapsed
                self.run._write(
                    "sdk.activity",
                    {
                        **self.metadata,
                        "operation_id": self.id,
                        "sdk": self.sdk_snapshot(),
                    },
                )
            if name == "assistant.turn_retry":
                from app.infrastructure.diagnostics.diagnostic_errors import technical_message

                if self.run is not None:
                    self.run._write(
                        "sdk.turn_retry",
                        {
                            **self.metadata,
                            "operation_id": self.id,
                            "observed_scope": "additional_model_inference_attempt_not_network_retry",
                            "reason": technical_message(getattr(data, "reason", "")),
                            "backoff_seconds": None,
                        },
                    )
            if name.startswith("model.call_"):
                from app.infrastructure.diagnostics.diagnostic_transport import (
                    SDKTrace,
                    model_event_metadata,
                )

                if name == "model.call_start":
                    # Model retries may create several logical dispatches within
                    # one application call. Message-only correlation must not
                    # reach back into an earlier observed dispatch.
                    self._model_error_ids = {}
                    self._model_message_ids = {}
                owner = self.run if self.run is not None else self
                if not hasattr(owner, "_sdk_trace"):
                    owner._sdk_trace = SDKTrace(started=owner.started)
                observed = model_event_metadata(data)
                admitted = owner._sdk_trace.observe(name, observed)
                if admitted and name != "model.call_failure" and self.run is not None:
                    self.run._write(
                        "sdk." + name,
                        {**self.metadata, "operation_id": self.id, "model_dispatch": observed},
                    )
            if name in ("session.error", "model.call_failure"):
                from app.infrastructure.diagnostics.diagnostic_errors import sdk_error_evidence

                evidence = sdk_error_evidence(data, event_name=name)
                message = getattr(
                    data, "error_message" if name == "model.call_failure" else "message", None
                )
                digest = (
                    hashlib.sha256(message.encode()).hexdigest()
                    if isinstance(message, str)
                    else None
                )
                # A model failure and the later session.error may be two views
                # of one incident. Never match across operations or by category.
                if not hasattr(self, "_model_error_ids"):
                    self._model_error_ids = {}
                if not hasattr(self, "_model_message_ids"):
                    self._model_message_ids = {}
                keys = [
                    key + ":" + evidence[key]
                    for key in ("provider_call_id", "api_call_id", "service_request_id")
                    if evidence.get(key)
                ]
                # Prefer the strongest supplied identifier. A shared outer
                # service id must not merge different provider-call ids.
                prior = self._model_error_ids.get(keys[0]) if keys else None
                if prior is None and not keys and name == "session.error" and digest is not None:
                    prior = self._model_message_ids.get(digest)
                    if digest in self._model_message_ids and prior is None:
                        evidence["source"]["model_failure_correlation"] = (
                            "ambiguous_message_no_shared_id"
                        )
                if prior is not None:
                    evidence["error_id"] = evidence["root_error_id"] = prior
                    evidence["nodes"][0]["error_id"] = prior
                for key in keys:
                    if key in self._model_error_ids:
                        if self._model_error_ids[key] != evidence["error_id"]:
                            # A service id can cover distinct provider calls.
                            # Keep its ambiguity instead of choosing the last.
                            self._model_error_ids[key] = None
                    elif len(self._model_error_ids) < 32:
                        self._model_error_ids[key] = evidence["error_id"]
                if name == "model.call_failure" and digest is not None:
                    if digest in self._model_message_ids:
                        if self._model_message_ids[digest] != evidence["error_id"]:
                            self._model_message_ids[digest] = None
                    elif len(self._model_message_ids) < 32:
                        self._model_message_ids[digest] = evidence["error_id"]
                if (
                    name == "session.error"
                    and digest is not None
                    and (digest in self.sdk_identities or len(self.sdk_identities) < 32)
                ):
                    # SDK send_and_wait raises the latest session.error. Refresh
                    # an existing entry even after the bounded table fills up.
                    self.sdk_identities[digest] = evidence["error_id"]
                    if (
                        evidence["source"].get("model_failure_correlation")
                        == "ambiguous_message_no_shared_id"
                    ):
                        if not hasattr(self, "sdk_ambiguous_error_ids"):
                            self.sdk_ambiguous_error_ids = set()
                        if len(self.sdk_ambiguous_error_ids) < 32:
                            self.sdk_ambiguous_error_ids.add(evidence["error_id"])
                if len(self.sdk_errors) < 8:
                    self.sdk_errors.append(evidence)
                if self.run is not None:
                    _remember_failure(self.run, evidence["error_id"], "sdk_event")
                    payload = {**self.metadata, "operation_id": self.id, "error": evidence}
                    if name == "model.call_failure":
                        payload["model_dispatch"] = observed
                    self.run._write("sdk.error", payload)
        except Exception:
            # A diagnostic callback must never throw into the provider event loop.
            pass

    def start(self):
        if self.run is not None:
            current = _task()
            if current is not None:
                target = _task_contexts.setdefault(current, {})
                target["last_operation_id"] = self.id
                if self.call_id is not None:
                    target["last_call_id"] = self.call_id
                job = self.run.active_jobs.get(self.metadata.get("job_execution_id"))
                if job is not None:
                    job.update(
                        {key: value for key, value in target.items() if key.startswith("last_")}
                    )
            if "timeout_seconds" in self.metadata:
                self.metadata["timeout"] = {
                    "configured_seconds": self.metadata["timeout_seconds"],
                    "configuration_source": "app.adapters.outbound.copilot.copilot_models.task_timeout"
                    if self.name == "send_and_wait"
                    else "application_call_site",
                    "enforcing_layer": "sdk.send_and_wait"
                    if self.name == "send_and_wait"
                    else "application_asyncio.wait_for"
                    if self.name
                    in (
                        "client.start",
                        "models.list",
                        "session.abort",
                        "session.disconnect",
                        "client.stop",
                    )
                    else "nested_operation",
                    "scope": "idle_wait_after_send_returns"
                    if self.name == "send_and_wait"
                    else "operation",
                    "observed_expiry": False,
                    "transport_timeout_seconds": None,
                    "transport_timeout_observability": "not_exposed",
                }
            self.run._write(
                "operation.start",
                {
                    **self.metadata,
                    "operation": self.name,
                    "operation_id": self.id,
                    "parent_operation_id": self.parent_id,
                },
            )

    def finish(self, error):
        if self.run is None:
            return
        metadata = {
            **self.metadata,
            "operation": self.name,
            "operation_id": self.id,
            "parent_operation_id": self.parent_id,
            "duration_seconds": round(time.monotonic() - self.started, 6),
            "status": "cancelled"
            if isinstance(error, asyncio.CancelledError)
            else "failed"
            if error is not None
            else "completed",
        }
        if self.sdk_counts or self.sdk_errors or self.name in ("structured.call", "vision.call"):
            metadata["sdk"] = {**self.sdk_snapshot(), "errors": self.sdk_errors}
        else:
            # Nested create/disconnect/wait scopes never receive this call's SDK
            # callback. Repeating an empty snapshot and the run trace on each
            # end consumes most of the file without adding observations.
            metadata["sdk_events_observed"] = False
        if error is not None:
            metadata["error"] = error_evidence(error)
            metadata["origin_error_ids"] = metadata["error"].get("origin_error_ids", [])
            if isinstance(error, asyncio.CancelledError):
                metadata["cancellation"] = cancellation_metadata()
            if isinstance(error, TimeoutError) and "timeout" in metadata:
                metadata["timeout"] = {
                    **metadata["timeout"],
                    "observed_timeout_exception": True,
                    "observed_expiry": None,
                    "exact_trigger": "not_proven_by_exception_type_alone",
                }
                cancelled = _deadline_cancellation(
                    error, metadata["timeout"].get("enforcing_layer")
                )
                if cancelled is not None:
                    metadata["timeout"].update(
                        observed_expiry=True,
                        exact_trigger="asyncio_wait_for_deadline",
                        expiry_evidence="adjacent_wait_for_and_timeout_exit_frames",
                        observation_point="timeout_exception_unwound",
                    )
                    self.run._write(
                        "timeout.observed",
                        {
                            **self.metadata,
                            "operation_id": self.id,
                            "timeout": metadata["timeout"],
                            "cancellation": {
                                "source": "timeout",
                                "attribution": "deadline_observed_after_cancellation",
                                "cancelled_error_id": self.run.identify(cancelled),
                            },
                        },
                        terminal=True,
                    )
        if self.name == "session.create" and error is None:
            self.run.pending_sessions.add(self.call_id)
        elif self.name == "session.disconnect" and error is None:
            self.run.pending_sessions.discard(self.call_id)
        elif (
            self.name in ("client.stop", "client.force_stop")
            and error is None
            and not self.run.stop_incomplete
        ):
            self.run.pending_sessions.clear()
        metadata["session_count"] = len(self.run.pending_sessions)
        metadata["session_count_basis"] = "created_without_confirmed_disconnect_or_client_stop"
        self.run._write("operation.end", metadata, terminal=True)


class _NoOperation:
    run = None
    id = None

    def event(self, *_args, **_kwargs):
        pass

    def on_sdk_event(self, _event):
        pass

    def finish(self, _error):
        pass


@contextmanager
def operation(name, **metadata):
    try:
        op = Operation(name, metadata)
        op.start()
    except Exception:
        run = _current_run.get()
        if run is not None:
            _issue(run.directory, run.project_id, "diagnostic_operation_failed")
        op = _NoOperation()
    token = _current_operation.set(op)
    error = None
    try:
        yield op
    except BaseException as exc:
        error = exc
        raise
    finally:
        try:
            op.finish(error)
        except Exception:
            pass
        _current_operation.reset(token)


def context_metadata():
    """The current job/stage context, e.g. for the live view."""
    return dict(_current_metadata.get() or {})


def record(event, **metadata):
    if observe := _live_observe():
        observe(event, {**(_current_metadata.get() or {}), **metadata})
    run = _current_run.get()
    if run is not None:
        try:
            run.event(event, **metadata)
        except Exception:
            _issue(run.directory, run.project_id, "diagnostic_write_failed")


def export_diagnostics(directory, project_id):
    result = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _utc(),
        "project_id": str(project_id),
        "runs": [],
        "history": [],
        "issues": [],
        "observability": OBSERVABILITY,
        "interpretation": {
            "proxy_configuration_is_not_proof_of_proxy_use": True,
            "unfinished_run_does_not_prove_network_or_process_failure": True,
            "error_categories_are_signals_not_confirmed_root_causes": True,
            "first_observed_failure_is_not_automatically_cause_of_parallel_errors": True,
            "lifetime_job_attempt_is_not_sdk_or_network_retry": True,
            "compare_job_populations_before_interpreting_failure_rates": True,
        },
        "transport": {**empty_transport(), "execution_id": None, "scope": "latest_execution"},
        "retention": {
            "max_detail_runs": MAX_RUNS,
            "max_run_bytes": MAX_RUN_BYTES,
            "max_project_detail_bytes": MAX_PROJECT_BYTES,
            "max_compact_runs": 500,
            "max_compact_bytes": 2 * 1024 * 1024,
        },
    }
    if not storage.flush():
        result["issues"].append("diagnostic_writer_pending_or_blocked")
    try:
        folder = _project_path(directory, project_id)
        history = storage.read_json(folder / "history.json", {"runs": [], "discarded_summaries": 0})
        result["history"] = history.get("runs", [])
        result["retention"]["discarded_summaries"] = history.get("discarded_summaries", 0)
        result["retention"].update(storage.read_json(folder / "retention.json", {}))
        files = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in files[:MAX_RUNS]:
            try:
                events, malformed = storage.read_events(path, MAX_RUN_BYTES)
            except OSError:
                result["issues"].append("diagnostic_run_unreadable")
                continue
            if not events:
                result["issues"].append("empty_or_unreadable_run")
                continue
            with _issues_lock:
                active = path in _active_paths
            summary = summarize_run(events, active=active, malformed=malformed)
            result["runs"].append({**summary, "events": events})
            # Current full detail takes precedence over an older compact snapshot.
            result["history"] = [
                h for h in result["history"] if h.get("execution_id") != summary["execution_id"]
            ]
            result["history"].append(compact_summary(summary))
        result["history"].sort(key=lambda r: r.get("started_at") or "")
        if result["history"]:
            latest = result["history"][-1]
            result["transport"].update(
                latest.get("transport", {}), execution_id=latest["execution_id"]
            )
        result["summary"] = {
            "retained_executions": len(result["history"]),
            "retained_detailed_executions": len(result["runs"]),
            "completed_executions": sum(r.get("status") == "completed" for r in result["history"]),
            "completed_with_warnings_executions": sum(
                r.get("status") == "completed_with_warnings" for r in result["history"]
            ),
            "failed_executions": sum(r.get("status") == "failed" for r in result["history"]),
            "observation_start": result["history"][0].get("started_at")
            if result["history"]
            else None,
            "observation_end": result["generated_at"],
            "long_term_degradation": "not_inferred_compare_resource_samples_timings_and_job_populations",
            "history_scope": "this_project_only_process_identity_allows_cross_export_comparison",
        }
    except Exception:
        result["issues"].append("diagnostic_read_failed")
    with _issues_lock:
        result["issues"].extend(_issues.get((str(Path(directory).absolute()), str(project_id)), []))
    result["issues"] = sorted(set(result["issues"]))
    return result


async def flush_diagnostics(timeout=2):
    """Bounded diagnostic-only shutdown barrier; never obstruct the event loop."""
    try:
        return await asyncio.to_thread(storage.flush, timeout)
    except Exception:
        return False
