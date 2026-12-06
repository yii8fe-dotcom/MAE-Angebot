"""Summaries describe observed calls and job populations, never inferred network retries."""

from collections import Counter, OrderedDict, defaultdict
from threading import RLock

from app.infrastructure.diagnostics.diagnostic_transport import summarize_transports

OBSERVABILITY = {
    "sdk_events_are_not_network_attempts": True,
    "model_call_events": "logical_model_dispatch_not_verified_network_attempts",
    "network_attempts_and_backoff": "not_exposed_by_supported_sdk_events",
    "dns_connect_proxy_connect_tls_handshake": "not_separately_observable",
    "proxy_route": "selected_env_or_direct_in_transport_section",
    "model_transport": "per_client_handler_observes_http_requests_websocket_frames_and_pongs",
    "trust_store_contents": "not_observed",
    "sdk_first_content": "content_presence_only_not_content_or_network_first_byte",
    "cancellation": "explicit_sources_recorded_otherwise_unknown_with_candidates",
    "missing_events_after_hard_exit": "unflushed_queue_tail_cannot_be_reconstructed",
    "error_message_policy": "sanitized_technical_fields_with_field_availability_metadata",
}


def _integrity(complete, reasons=()):
    return {"complete": bool(complete), "incomplete_reasons": sorted(set(reasons))}


def _is_source_error(event):
    return event.get("event") in ("sdk.error", "provider.failure", "validation.error") or (
        event.get("event") == "operation.end"
        and event.get("status") == "failed"
        and event.get("operation")
        in ("send_and_wait", "session.create", "pdf.render", "client.start", "models.list")
    )


def _source_ids(error):
    return error.get("origin_error_ids") or ([error["error_id"]] if error.get("error_id") else [])


def _ambiguous_correlation(error):
    return (
        error.get("source", {}).get("model_failure_correlation") == "ambiguous_message_no_shared_id"
    )


def _sdk_failure_observations(events, calls, end, detail_reasons):
    """Count observations separately from failed calls and unobservable root causes."""
    failures = Counter()
    sessions = 0
    for item in events:
        if item.get("event") != "sdk.error":
            continue
        source = item.get("error", {}).get("source", {}).get("event")
        if source == "model.call_failure":
            failures[item.get("call_id")] += 1
        elif source == "session.error":
            sessions += 1
    trace = (end or {}).get("sdk_trace", {})
    seen = trace.get("seen")
    trace_complete = isinstance(seen, dict)
    count = seen.get("model.call_failure", 0) if trace_complete else sum(failures.values())
    outcomes = Counter()
    known_calls = set()
    reasons = set(detail_reasons)
    for call in calls:
        identifier = call["call_id"]
        known_calls.add(identifier)
        sdk = call.get("sdk_timing_relative_to_call_start", {})
        observed = max(
            failures[identifier], sdk.get("event_counts", {}).get("model.call_failure", 0)
        )
        if observed:
            outcomes[call["status"]] += 1
    unmatched = sum(
        count for identifier, count in failures.items() if identifier not in known_calls
    )
    if unmatched:
        reasons.add("model_failure_call_boundary_not_observed")
    if sum(failures.values()) != count:
        reasons.add("model_failure_details_missing")
    if outcomes["unfinished"]:
        reasons.add("affected_call_outcome_not_observed")
    return {
        "model_failure_events": count,
        "model_failure_events_integrity": {
            **_integrity(
                trace_complete or not detail_reasons, () if trace_complete else detail_reasons
            ),
            "basis": "final_sdk_event_counters" if trace_complete else "retained_sdk_error_events",
        },
        "session_error_events": sessions,
        "session_error_events_integrity": _integrity(not detail_reasons, detail_reasons),
        "affected_calls": {
            "observed_calls": sum(outcomes.values()),
            "eventually_successful_calls": outcomes["completed"],
            "failed_calls": outcomes["failed"],
            "cancelled_calls": outcomes["cancelled"],
            "unfinished_calls": outcomes["unfinished"],
            "unmatched_failure_events": unmatched,
            **_integrity(not reasons, reasons),
            "basis": "model_failure_observations_joined_to_send_and_wait_outcomes",
        },
        "independent_root_cause_count": None,
        "network_attempt_count": None,
        "meaning": "runtime_error_observations_can_repeat_within_a_call_that_may_still_succeed",
    }


def _job_counts(job):
    counts = Counter({"observed_job_executions": 1})
    disposition = job.get("disposition", "unknown")
    status = job.get("status", "unfinished")
    counts[disposition + "_jobs"] += 1
    if disposition in ("new", "resumed"):
        counts["attempted_jobs"] += 1
    if job.get("independent_provider_failure"):
        counts["jobs_with_provider_failure_attempts"] += 1
        if status == "completed":
            counts["recovered_jobs"] += 1
        elif status in ("failed", "cancelled"):
            counts["independently_failed_jobs"] += 1
    elif status == "cancelled":
        source = job.get("cancellation", {}).get("source", "unknown")
        # A fixed vocabulary also bounds counter-key growth for malformed callers.
        if source not in ("user", "timeout", "peer_failure", "shutdown", "unknown", "external"):
            source = "unknown"
        counts["cancelled_jobs"] += 1
        counts["cancelled_" + source + "_jobs"] += 1
        if job.get("cancellation", {}).get("candidate_source") == "peer_failure":
            counts["cancelled_with_peer_failure_candidate_jobs"] += 1
    elif status == "failed" and disposition != "cache_invalid":
        counts["other_failed_jobs"] += 1
    if status == "completed":
        counts["completed_jobs"] += 1
    elif status == "unfinished":
        counts["unfinished_jobs"] += 1
    elif status == "not_executed":
        counts["not_executed_jobs"] += 1
    return counts


def _jobs_summary(counts, reasons):
    failed = counts["independently_failed_jobs"] + counts["other_failed_jobs"]
    denominator = counts["attempted_jobs"]
    observed = failed / denominator if denominator else None
    integrity = _integrity(not reasons, reasons)
    return {
        **dict(counts),
        "observed_job_executions": counts["observed_job_executions"],
        **integrity,
        "failure_fraction": {
            "numerator": failed,
            "denominator": denominator,
            "definition": "failed_attempted_jobs_excludes_cache_paths_includes_cancelled_in_denominator",
            "value": observed if not reasons else None,
            "observed_value": observed,
            **integrity,
        },
    }


class SummaryAccumulator:
    """Count sanitized observations before detail admission, with bounded identity state.

    Only active scopes and a fixed recent-identity window are retained. Cache hits
    are counted once at lifecycle and released at job.end; completed IDs never
    accumulate with run length. Overflow is explicit and makes metrics incomplete.
    The normal application emits ordered start/lifecycle/outcome/end boundaries.
    The small recent window only deduplicates immediate repeated notifications;
    it is deliberately not a claim of arbitrary historical replay deduplication.
    """

    def __init__(self, max_active=4096, max_recent=256, max_error_ids=4096):
        self.max_active = max(1, int(max_active))
        self.max_recent = max(1, int(max_recent))
        self.max_error_ids = max(1, int(max_error_ids))
        self._jobs = {}
        self._calls = {}
        self._recent_jobs = OrderedDict()
        self._recent_calls = OrderedDict()
        self._job_counts = Counter()
        self._call_counts = Counter()
        self._job_reasons = set()
        self._call_reasons = set()
        self._source_errors = {}
        self._error_counts = Counter()
        self._error_reasons = set()
        self._error_category_reasons = set()
        self._unidentified_source_events = 0
        self._lock = RLock()
        self.observed_events = 0
        self.as_of_elapsed_seconds = None
        self.retry_scheduled_events = 0
        self.capacity_rejections = 0

    def _remember(self, recent, identifier):
        recent[identifier] = True
        recent.move_to_end(identifier)
        if len(recent) > self.max_recent:
            recent.popitem(last=False)

    def _job(self, item):
        identifier = item.get("job_execution_id")
        if not identifier or identifier in self._recent_jobs:
            return None
        if identifier not in self._jobs:
            if len(self._jobs) >= self.max_active:
                self._job_reasons.add("active_job_capacity_exceeded")
                self.capacity_rejections += 1
                return None
            self._jobs[identifier] = {"status": "unfinished"}
        return self._jobs[identifier]

    def observe(self, item):
        with self._lock:
            self.observed_events += 1
            self.as_of_elapsed_seconds = item.get("elapsed_seconds", self.as_of_elapsed_seconds)
            kind = item.get("event")
            if _ambiguous_correlation(item.get("error", {})):
                self._error_reasons.add("source_error_correlation_ambiguous")
                for identifier in _source_ids(item["error"]):
                    if (
                        identifier not in self._source_errors
                        and len(self._source_errors) >= self.max_error_ids
                    ):
                        self._error_reasons.add("source_error_identity_capacity_exceeded")
                        continue
                    previous = self._source_errors.get(identifier)
                    if previous:
                        self._error_counts.subtract(previous)
                        self._error_counts = +self._error_counts
                    # None reserves a bounded identity slot without treating this
                    # unresolved SDK view as an additional independent source.
                    self._source_errors[identifier] = None
            if item.get("error_identity_complete") is False:
                self._error_reasons.add("source_error_identity_unreliable")
            if _is_source_error(item):
                error = item.get("error", {})
                identifiers = _source_ids(error)
                if error.get("origin_identity_complete") is False:
                    self._error_reasons.add("source_error_origins_incomplete")
                if error.get("error_identity_complete") is False:
                    self._error_reasons.add("source_error_identity_unreliable")
                    if not error.get("unresolved_error_id"):
                        identifiers = []
                identifiers = [i for i in identifiers if i != error.get("unresolved_error_id")]
                if error.get("omitted_relations", 0):
                    self._error_category_reasons.add("source_error_graph_incomplete")
                if error.get("extraction_incomplete"):
                    self._error_category_reasons.add("source_error_extraction_incomplete")
                if not identifiers:
                    self._unidentified_source_events += 1
                    self._error_reasons.add("source_error_identity_not_available")
                for identifier in identifiers:
                    if identifier not in self._source_errors:
                        if len(self._source_errors) >= self.max_error_ids:
                            self._error_reasons.add("source_error_identity_capacity_exceeded")
                            continue
                        self._source_errors[identifier] = set()
                    known = self._source_errors[identifier]
                    if known is None:
                        continue
                    categories = set(error.get("categories", []))
                    self._error_counts.update(categories - known)
                    known.update(categories)
            if kind == "retry.scheduled":
                self.retry_scheduled_events += 1
            is_send = (
                kind in ("operation.start", "operation.end")
                and item.get("operation") == "send_and_wait"
            )
            relevant_job = (
                kind
                in (
                    "job.start",
                    "job.lifecycle",
                    "job.completed",
                    "job.skipped",
                    "job.error",
                    "job.end",
                    "provider.failure",
                )
                or is_send
            )
            job = self._job(item) if relevant_job else None
            if job is not None:
                if kind == "job.lifecycle":
                    disposition = item.get("disposition", "unknown")
                    if disposition not in (
                        "new",
                        "resumed",
                        "cache_reused",
                        "cached_incomplete",
                        "cached_validation_rejection",
                        "cache_invalid",
                    ):
                        disposition = "unknown"
                    previous = job.get("disposition")
                    if previous is not None and previous != disposition:
                        self._job_reasons.add("conflicting_job_lifecycle")
                    job["disposition"] = disposition
                    if disposition == "cache_reused":
                        job["status"] = "cache_reused"
                    elif disposition in ("cached_incomplete", "cached_validation_rejection"):
                        job["status"] = "not_executed"
                elif kind == "job.completed":
                    job["status"] = "completed"
                elif kind == "job.skipped" and item.get("status") == "not_executed":
                    job["status"] = "not_executed"
                elif kind == "job.error":
                    cancelled = "cancelled" in item.get("error", {}).get("categories", [])
                    job["status"] = "cancelled" if cancelled else "failed"
                    job["cancellation"] = item.get("cancellation", {})
                if kind == "provider.failure" or (
                    is_send and kind == "operation.end" and item.get("status") == "failed"
                ):
                    job["independent_provider_failure"] = True
                if kind == "job.end":
                    if "disposition" not in job or job.get("disposition") == "unknown":
                        self._job_reasons.add("missing_or_unknown_job_lifecycle")
                    if job["status"] == "unfinished":
                        self._job_reasons.add("missing_job_outcome")
                    self._job_counts.update(_job_counts(job))
                    identifier = item["job_execution_id"]
                    del self._jobs[identifier]
                    self._remember(self._recent_jobs, identifier)
            if not is_send:
                return
            identifier = item.get("operation_id") or item.get("call_id")
            if not identifier:
                self._call_reasons.add("missing_call_identity")
                return
            if identifier in self._recent_calls:
                return
            if identifier not in self._calls:
                if len(self._calls) >= self.max_active:
                    self._call_reasons.add("active_call_capacity_exceeded")
                    self.capacity_rejections += 1
                    return
                self._calls[identifier] = {"started": False}
            call = self._calls[identifier]
            if kind == "operation.start":
                call["started"] = True
                return
            self._call_counts["observed_calls"] += 1
            self._call_counts["observed_finished_calls"] += 1
            self._call_counts["observed_started_calls"] += int(call["started"])
            if not call["started"]:
                self._call_counts["missing_start_calls"] += 1
                self._call_reasons.add("missing_call_start")
            status = item.get("status")
            status_key = {
                "completed": "successful_calls",
                "failed": "failed_calls",
                "cancelled": "cancelled_calls",
            }.get(status)
            if status_key:
                self._call_counts[status_key] += 1
            else:
                self._call_reasons.add("unknown_call_outcome")
            del self._calls[identifier]
            self._remember(self._recent_calls, identifier)

    def snapshot(self):
        with self._lock:
            job_counts = self._job_counts.copy()
            job_reasons = set(self._job_reasons)
            for job in self._jobs.values():
                job_counts.update(_job_counts(job))
                if job.get("disposition", "unknown") == "unknown":
                    job_reasons.add("missing_or_unknown_job_lifecycle")
            if self._jobs:
                job_reasons.add("open_job_scopes")
            call_counts = self._call_counts.copy()
            call_counts["observed_calls"] += len(self._calls)
            call_counts["observed_started_calls"] += sum(c["started"] for c in self._calls.values())
            call_counts["unfinished_calls"] = len(self._calls)
            call_counts["missing_end_calls"] = len(self._calls)
            call_reasons = set(self._call_reasons)
            if self._calls:
                call_reasons.add("missing_call_end")
            calls = {
                key: call_counts[key]
                for key in (
                    "observed_calls",
                    "observed_started_calls",
                    "observed_finished_calls",
                    "successful_calls",
                    "failed_calls",
                    "cancelled_calls",
                    "unfinished_calls",
                    "missing_start_calls",
                    "missing_end_calls",
                )
            }
            calls.update(network_attempt_count=None, **_integrity(not call_reasons, call_reasons))
            reasons = (
                job_reasons | call_reasons | self._error_reasons | self._error_category_reasons
            )
            return {
                "version": 1,
                "basis": "events_observed_before_detail_queue",
                "observed_events": self.observed_events,
                "as_of_elapsed_seconds": self.as_of_elapsed_seconds,
                **_integrity(not reasons, reasons),
                "jobs": _jobs_summary(job_counts, job_reasons),
                "provider_calls": calls,
                "source_errors": {
                    "observed_unique_error_ids": sum(
                        value is not None for value in self._source_errors.values()
                    ),
                    "categories": dict(self._error_counts),
                    "unidentified_source_events": self._unidentified_source_events,
                    "basis": "unique_source_error_ids_excluding_propagation_and_cleanup",
                    "observed_count_basis": "reliably_identified_source_ids_only",
                    **_integrity(not self._error_reasons, self._error_reasons),
                    "category_integrity": _integrity(
                        not (self._error_reasons | self._error_category_reasons),
                        self._error_reasons | self._error_category_reasons,
                    ),
                },
                "retry_scheduled_events": self.retry_scheduled_events,
                "state": {
                    "active_jobs": len(self._jobs),
                    "active_calls": len(self._calls),
                    "active_capacity_per_kind": self.max_active,
                    "recent_identity_capacity_per_kind": self.max_recent,
                    "recent_job_identities": len(self._recent_jobs),
                    "recent_call_identities": len(self._recent_calls),
                    "capacity_rejections": self.capacity_rejections,
                    "source_error_identities": len(self._source_errors),
                    "source_error_identity_capacity": self.max_error_ids,
                },
            }


def summarize_run(events, *, active=False, malformed=False):
    start = next((e for e in events if e["event"] == "run.start"), events[0] if events else {})
    end = next((e for e in reversed(events) if e["event"] == "run.end"), None)
    starts = {
        e["operation_id"]: e
        for e in events
        if e["event"] == "operation.start" and e.get("operation_id")
    }
    ends = {
        e["operation_id"]: e
        for e in events
        if e["event"] == "operation.end" and e.get("operation_id")
    }
    ended = set(ends)
    by_call = defaultdict(
        lambda: {"sdk": {}, "phases": [], "milestones": [], "model_dispatches": []}
    )
    waits_by_job = defaultdict(list)
    transport_reports = {}
    for event in events:
        if "transport_report" in event:
            transport_reports[event["transport_client_id"]] = event["transport_report"]
        call_id = event.get("call_id") or event.get("operation_id")
        if call_id:
            context = by_call[call_id]
            if event["event"] == "operation.end":
                if event.get("operation_id") == call_id:
                    context["sdk"] = event.get("sdk", {})
                if event.get("operation") in (
                    "session.create",
                    "session.abort",
                    "session.disconnect",
                ):
                    context["phases"].append(
                        {
                            "operation": event.get("operation"),
                            "operation_id": event.get("operation_id"),
                            "duration_seconds": event.get("duration_seconds"),
                            "status": event.get("status"),
                            "error_id": event.get("error", {}).get("error_id"),
                            "cancellation": event.get("cancellation"),
                        }
                    )
            if event["event"] in (
                "sdk.first_event",
                "sdk.first_content",
                "sdk.error",
                "provider.failure",
            ):
                context["milestones"].append(
                    {
                        "event": event["event"],
                        "timestamp": event.get("timestamp"),
                        "elapsed_seconds": event.get("elapsed_seconds"),
                        **(
                            {
                                "source_event": event["error"].get("source", {}).get("event"),
                                "error_id": event["error"].get("error_id"),
                            }
                            if event.get("error")
                            else {}
                        ),
                    }
                )
            if isinstance(event.get("model_dispatch"), dict):
                context["model_dispatches"].append(
                    {
                        "event": event["event"],
                        "source_event": event.get("error", {}).get("source", {}).get("event"),
                        "elapsed_seconds": event.get("elapsed_seconds"),
                        "model_dispatch": event["model_dispatch"],
                        "error_id": event.get("error", {}).get("error_id"),
                        "meaning": "logical_model_dispatch_not_verified_network_attempt",
                    }
                )
        if event["event"] == "job.acquired" and event.get("job_execution_id"):
            waits_by_job[event["job_execution_id"]].append(
                {
                    "kind": event.get("queue_kind"),
                    "seconds": event.get("wait_seconds"),
                    "retry_attempt": event.get("retry_attempt"),
                }
            )
    detail_truncated = bool(
        (end or {}).get("truncated")
        or malformed
        or any(e.get("dropped_events_before", 0) for e in events)
    )
    detail_reasons = []
    if detail_truncated:
        detail_reasons.append("detail_events_incomplete")
    if not end:
        detail_reasons.append("run_terminal_not_observed")
    if start.get("event") != "run.start":
        detail_reasons.append("run_start_not_observed")
    counters = (end or {}).get("summary_counters")
    counters_final = isinstance(counters, dict) and counters.get("version") == 1
    if not counters_final:
        counters = next(
            (
                e.get("summary_counters")
                for e in reversed(events)
                if e["event"] == "diagnostic.health"
                and isinstance(e.get("summary_counters"), dict)
                and e["summary_counters"].get("version") == 1
            ),
            None,
        )
    calls = []
    send_ids = dict.fromkeys(
        e["operation_id"]
        for e in events
        if e["event"] in ("operation.start", "operation.end")
        and e.get("operation") == "send_and_wait"
        and e.get("operation_id")
    )
    for operation_id in send_ids:
        initial, final = starts.get(operation_id), ends.get(operation_id)
        event = {**(initial or {}), **(final or {})}
        parent = starts.get(event.get("parent_operation_id"), {})
        call_id = event.get("call_id") or parent.get("operation_id") or operation_id
        context = by_call[call_id]
        timeline_reasons = set(detail_reasons)
        if initial is None:
            timeline_reasons.add("missing_call_start")
        if final is None:
            timeline_reasons.add("missing_call_end")
        sdk_reasons = set(timeline_reasons)
        sdk_observed = "sdk" in ends.get(call_id, {})
        if not sdk_observed:
            sdk_reasons.add("call_sdk_snapshot_not_observed")
        sdk_counts = context["sdk"].get("event_counts", {})
        if sdk_counts.get("session.error", 0) + sdk_counts.get("model.call_failure", 0) > len(
            context["sdk"].get("errors", [])
        ):
            sdk_reasons.add("sdk_error_snapshot_details_limited")
        calls.append(
            {
                "call_id": call_id,
                "operation_id": event["operation_id"],
                "job_id": event.get("job_id", parent.get("job_id")),
                "job_execution_id": event.get("job_execution_id", parent.get("job_execution_id")),
                "job_attempt": event.get("job_attempt", parent.get("job_attempt")),
                "retry_attempt": event.get("retry_attempt", parent.get("retry_attempt")),
                "started_at": (initial or {}).get("timestamp"),
                "send_start_elapsed_seconds": (initial or {}).get("elapsed_seconds"),
                "duration_seconds": (final or {}).get("duration_seconds"),
                "configured_timeout_seconds": event.get("timeout_seconds"),
                "timeout": event.get("timeout"),
                "status": (final or {}).get("status", "unfinished"),
                "boundaries": {
                    "start_observed": initial is not None,
                    "end_observed": final is not None,
                },
                "detail_integrity": _integrity(not timeline_reasons, timeline_reasons),
                "sdk_detail_integrity": {
                    **_integrity(not sdk_reasons, sdk_reasons),
                    "snapshot_observed": sdk_observed,
                    "scope": "supported_sdk_observations_not_network_attempts",
                },
                "error_id": event.get("error", {}).get("error_id"),
                "origin_error_ids": event.get("error", {}).get("origin_error_ids", []),
                "categories": event.get("error", {}).get("categories", []),
                "cancellation": event.get("cancellation"),
                "milestones": context["milestones"],
                "sdk_timing_relative_to_call_start": context["sdk"],
                "model_dispatch_observations": context["model_dispatches"],
                "phases": context["phases"],
                "queue_waits": waits_by_job.get(event.get("job_execution_id"), []),
            }
        )
    jobs = {}
    for event in events:
        identifier = event.get("job_execution_id")
        if not identifier:
            continue
        job = jobs.setdefault(identifier, {"job_id": event.get("job_id"), "status": "unfinished"})
        if event["event"] == "job.lifecycle":
            job["disposition"] = event.get("disposition", "unknown")
            job["prior_attempts"] = event.get("prior_attempts", 0)
            if event.get("disposition") == "cache_reused":
                job["status"] = "cache_reused"
            elif event.get("disposition") in ("cached_incomplete", "cached_validation_rejection"):
                job["status"] = "not_executed"
        if event["event"] == "job.completed":
            job["status"] = "completed"
        if event["event"] == "job.skipped" and event.get("status") == "not_executed":
            job["status"] = "not_executed"
        if event["event"] == "provider.failure" or (
            event["event"] == "operation.end"
            and event.get("operation") == "send_and_wait"
            and event.get("status") == "failed"
        ):
            job["independent_provider_failure"] = True
        if event["event"] == "job.error":
            categories = event.get("error", {}).get("categories", [])
            job["status"] = "cancelled" if "cancelled" in categories else "failed"
            job["cancellation"] = event.get("cancellation", {})
        if "job_attempt" in event:
            job["last_lifetime_attempt"] = event["job_attempt"]
        for key in ("pool_id", "pool_item_index"):
            if key in event:
                job[key] = event[key]
    jobs_by_pool_item = defaultdict(list)
    for job in jobs.values():
        if "pool_id" in job and "pool_item_index" in job:
            jobs_by_pool_item[job["pool_id"], job["pool_item_index"]].append(job)
    for event in events:
        if event["event"] == "pool.item_cancelled":
            for job in jobs_by_pool_item.get(
                (event.get("pool_id"), event.get("pool_item_index")), []
            ):
                if job["status"] == "cancelled":
                    job["cancellation"] = event.get("cancellation", job.get("cancellation", {}))
    counts = Counter()
    job_reasons = set()
    for job in jobs.values():
        counts.update(_job_counts(job))
        if job.get("disposition", "unknown") == "unknown":
            job_reasons.add("missing_or_unknown_job_lifecycle")
        if job["status"] == "unfinished":
            job_reasons.add("missing_job_outcome")
    call_reasons = set()
    if detail_truncated:
        job_reasons.add("detail_events_incomplete")
        call_reasons.add("detail_events_incomplete")
    if not end:
        job_reasons.add("run_terminal_not_observed")
        call_reasons.add("run_terminal_not_observed")
    if start.get("event") != "run.start":
        job_reasons.add("run_start_not_observed")
        call_reasons.add("run_start_not_observed")
    if any(not c["boundaries"]["start_observed"] for c in calls):
        call_reasons.add("missing_call_start")
    if any(not c["boundaries"]["end_observed"] for c in calls):
        call_reasons.add("missing_call_end")
    job_metrics = _jobs_summary(counts, job_reasons)
    call_metrics = {
        "observed_calls": len(calls),
        "observed_started_calls": sum(c["boundaries"]["start_observed"] for c in calls),
        "observed_finished_calls": sum(c["boundaries"]["end_observed"] for c in calls),
        "successful_calls": sum(c["status"] == "completed" for c in calls),
        "failed_calls": sum(c["status"] == "failed" for c in calls),
        "cancelled_calls": sum(c["status"] == "cancelled" for c in calls),
        "unfinished_calls": sum(c["status"] == "unfinished" for c in calls),
        "missing_start_calls": sum(not c["boundaries"]["start_observed"] for c in calls),
        "missing_end_calls": sum(not c["boundaries"]["end_observed"] for c in calls),
        "network_attempt_count": None,
        **_integrity(not call_reasons, call_reasons),
    }
    metrics_source = "retained_detail_events"
    if counters:
        metrics_source = (
            "final_prequeue_counters" if counters_final else "partial_prequeue_checkpoint"
        )
        # Copy these small aggregates; export must not mutate stored event dictionaries.
        job_metrics = {
            **counters["jobs"],
            "failure_fraction": dict(counters["jobs"]["failure_fraction"]),
        }
        call_metrics = dict(counters["provider_calls"])
        for metric in (job_metrics, job_metrics["failure_fraction"], call_metrics):
            metric["as_of_elapsed_seconds"] = counters.get("as_of_elapsed_seconds")
            if not counters_final:
                metric.update(
                    _integrity(
                        False,
                        [
                            *metric.get("incomplete_reasons", []),
                            "only_partial_counter_checkpoint_available",
                        ],
                    )
                )
        if not counters_final:
            job_metrics["failure_fraction"]["value"] = None
    error_ids = set()
    legacy_error_events = 0
    unidentified_source_events = 0
    categories = Counter()
    source_reasons = set(detail_reasons)
    category_reasons = set()
    ambiguous_source_ids = {
        identifier
        for item in events
        if _ambiguous_correlation(item.get("error", {}))
        for identifier in _source_ids(item["error"])
    }
    if ambiguous_source_ids:
        source_reasons.add("source_error_correlation_ambiguous")
    for event in events:
        if not _is_source_error(event):
            continue
        error = event.get("error", {})
        identifiers = [
            identifier
            for identifier in _source_ids(error)
            if identifier not in ambiguous_source_ids
        ]
        if error.get("origin_identity_complete") is False:
            source_reasons.add("source_error_origins_incomplete")
        if error.get("error_identity_complete") is False:
            source_reasons.add("source_error_identity_unreliable")
            if not error.get("unresolved_error_id"):
                identifiers = []
        identifiers = [i for i in identifiers if i != error.get("unresolved_error_id")]
        if error.get("omitted_relations", 0):
            category_reasons.add("source_error_graph_incomplete")
        if error.get("extraction_incomplete"):
            category_reasons.add("source_error_extraction_incomplete")
        for identifier in identifiers:
            if identifier not in error_ids:
                error_ids.add(identifier)
                categories.update(error.get("categories", []))
        if not identifiers:
            unidentified_source_events += 1
        if not identifiers and event.get("schema_version") == 1:
            legacy_error_events += 1
            categories.update(error.get("categories", []))
    error_integrity = _integrity(not source_reasons, source_reasons)
    error_basis = (
        "unique_source_error_ids_excluding_propagation_and_cleanup"
        if error_ids
        else "legacy_source_events_without_error_identity"
        if legacy_error_events
        else "legacy_export_no_error_identity"
    )
    observed_source_count = len(error_ids)
    source_counters = (counters or {}).get("source_errors")
    if source_counters:
        categories = Counter(source_counters.get("categories", {}))
        observed_source_count = source_counters.get("observed_unique_error_ids", 0)
        error_integrity = _integrity(
            source_counters.get("complete", False), source_counters.get("incomplete_reasons", [])
        )
        error_integrity["as_of_elapsed_seconds"] = counters.get("as_of_elapsed_seconds")
        error_basis = source_counters.get("basis", error_basis)
        if not counters_final:
            error_integrity.update(
                _integrity(
                    False,
                    [
                        *error_integrity["incomplete_reasons"],
                        "only_partial_counter_checkpoint_available",
                    ],
                )
            )
    elif unidentified_source_events:
        error_integrity.update(
            _integrity(
                False,
                [*error_integrity["incomplete_reasons"], "source_error_identity_not_available"],
            )
        )
    category_integrity = dict(
        (source_counters or {}).get(
            "category_integrity", _integrity(not category_reasons, category_reasons)
        )
    )
    category_integrity.update(
        _integrity(
            error_integrity["complete"] and category_integrity.get("complete", False),
            [
                *error_integrity["incomplete_reasons"],
                *category_integrity.get("incomplete_reasons", []),
            ],
        )
    )
    if "as_of_elapsed_seconds" in error_integrity:
        category_integrity["as_of_elapsed_seconds"] = error_integrity["as_of_elapsed_seconds"]
    if (end or {}).get("error_identity_complete") is False:
        for integrity in (error_integrity, category_integrity):
            integrity.update(
                _integrity(
                    False, [*integrity["incomplete_reasons"], "source_error_identity_unreliable"]
                )
            )
    resources = [e for e in events if e["event"] == "resource.sample"]
    stages = [
        {
            "stage": e.get("stage"),
            "disposition": e.get("disposition"),
            "reused_job_count": e.get("reused_job_count", 0),
        }
        for e in events
        if e["event"] == "pipeline.stage_completed"
    ]
    return {
        "execution_id": start.get("execution_id"),
        "run_id": start.get("run_id"),
        "started_at": start.get("timestamp"),
        "ended_at": end.get("timestamp") if end else None,
        "status": end.get("status") if end else "running" if active else "unfinished",
        "duration_seconds": end.get("elapsed_seconds") if end else None,
        "model": start.get("model"),
        "transport": (end or {}).get("transport")
        or summarize_transports(transport_reports.values()),
        "text_concurrency": start.get("text_concurrency"),
        "budgets": next(
            (
                {
                    key: value
                    for key, value in event.items()
                    if key.endswith("_tokens") or key == "output_budget_mode"
                }
                for event in reversed(events)
                if event["event"] == "budgets.resolved"
            ),
            None,
        ),
        "truncated": detail_truncated,
        "detail_integrity": {
            **_integrity(not detail_reasons, detail_reasons),
            "job_outcomes_and_call_timelines_basis": "retained_detail_events",
        },
        "metrics_source": metrics_source,
        "summary_counters": counters,
        "queue": (end or {}).get("queue"),
        "dropped_events": (end or {}).get(
            "dropped_events", max((e.get("dropped_events_before", 0) for e in events), default=0)
        ),
        "event_count": len(events),
        "error_categories": dict(categories),
        "error_categories_integrity": category_integrity,
        "source_error_count": {
            "value": observed_source_count if error_integrity["complete"] else None,
            "observed_value": observed_source_count,
            "observed_value_basis": "reliably_identified_source_ids_only",
            "meaning": "distinct_error_records_not_independent_failed_jobs_or_network_causes",
            **error_integrity,
        },
        "error_count_basis": error_basis,
        "jobs": job_metrics,
        "job_outcomes": jobs,
        "completed_stages": stages,
        "completed_stages_integrity": {
            **_integrity(not detail_reasons, detail_reasons),
            "basis": "retained_detail_events",
        },
        "provider_calls": call_metrics,
        "sdk_failure_observations": _sdk_failure_observations(events, calls, end, detail_reasons),
        "call_timelines": calls,
        "call_timelines_integrity": {
            **_integrity(not (detail_reasons or call_reasons), [*detail_reasons, *call_reasons]),
            "basis": "retained_detail_events",
        },
        "resource_samples": len(resources),
        "resource_samples_basis": "count_of_retained_resource_sample_events_not_all_samples_taken",
        "resource_samples_integrity": _integrity(not detail_reasons, detail_reasons),
        "first_resources": resources[0] if resources else None,
        "last_resources": resources[-1] if resources else None,
        "unfinished_operations": [
            {
                "operation_id": key,
                "operation": event.get("operation"),
                "started_at": event.get("timestamp"),
            }
            for key, event in starts.items()
            if key not in ended
        ],
    }


def compact_summary(summary):
    """Retain successful comparisons and denominators beyond detailed-log rotation."""
    return {
        key: value
        for key, value in summary.items()
        if key not in ("call_timelines", "unfinished_operations", "job_outcomes")
    }
