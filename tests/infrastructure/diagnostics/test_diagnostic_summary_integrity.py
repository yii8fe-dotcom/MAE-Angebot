"""Offline population accounting is independent of admission to the detail queue."""

import json

from app.infrastructure.diagnostics.diagnostic_summary import SummaryAccumulator, summarize_run


def event(kind, **fields):
    return {"schema_version": 3, "event": kind, "elapsed_seconds": 1, **fields}


def job_events(identifier, disposition="new", outcome="completed"):
    base = {"job_id": "fixture", "job_execution_id": identifier}
    result = [event("job.start", **base), event("job.lifecycle", disposition=disposition, **base)]
    if disposition != "cache_reused":
        if outcome == "completed":
            result.append(event("job.completed", **base))
        else:
            result.append(event("job.error", error={"categories": [outcome]}, **base))
    result.append(event("job.end", **base))
    return result


def call_events(identifier, *, status="completed", job=None):
    base = {"operation": "send_and_wait", "operation_id": identifier, "call_id": identifier}
    if job is not None:
        base["job_execution_id"] = job
    return [event("operation.start", **base), event("operation.end", status=status, **base)]


def observe(accumulator, events):
    for item in events:
        accumulator.observe(item)


def test_known_rejected_cache_paths_are_not_attempts_or_unknown_jobs():
    accumulator = SummaryAccumulator()
    captured = [event("run.start")]
    for disposition in ("cached_incomplete", "cached_validation_rejection"):
        base = {"job_execution_id": disposition, "job_id": disposition}
        captured.extend(
            [
                event("job.start", **base),
                event("job.lifecycle", disposition=disposition, status="not_executed", **base),
                event("job.skipped", status="not_executed", **base),
                event("job.end", **base),
            ]
        )
    captured.extend(
        [
            event("job.start", job_execution_id="invalid"),
            event("job.lifecycle", job_execution_id="invalid", disposition="cache_invalid"),
            event("job.error", job_execution_id="invalid", error={"categories": ["validation"]}),
            event("job.end", job_execution_id="invalid"),
            event("run.end", status="failed"),
        ]
    )
    observe(accumulator, captured)
    for jobs in (accumulator.snapshot()["jobs"], summarize_run(captured)["jobs"]):
        assert jobs["complete"]
        assert jobs["observed_job_executions"] == 3
        assert jobs["not_executed_jobs"] == 2
        assert jobs["cache_invalid_jobs"] == 1
        assert jobs.get("attempted_jobs", 0) == 0
        assert jobs.get("cache_reused_jobs", 0) == 0
        assert jobs.get("unfinished_jobs", 0) == 0
        assert jobs["failure_fraction"]["numerator"] == 0
        assert jobs["failure_fraction"]["denominator"] == 0


def test_cache_burst_has_exact_counters_and_constant_retained_identity_bound():
    accumulator = SummaryAccumulator(max_active=4, max_recent=8)
    for number in range(20_000):
        observe(accumulator, job_events(str(number), disposition="cache_reused"))
    snapshot = accumulator.snapshot()
    assert snapshot["complete"]
    assert snapshot["jobs"]["observed_job_executions"] == 20_000
    assert snapshot["jobs"]["cache_reused_jobs"] == 20_000
    assert snapshot["jobs"]["failure_fraction"]["denominator"] == 0
    assert snapshot["state"]["active_jobs"] == 0
    assert snapshot["state"]["recent_job_identities"] == 8
    assert len(json.dumps(snapshot)) < 4000


def test_repeated_failure_and_completion_propagation_are_one_recovered_job():
    accumulator = SummaryAccumulator()
    items = job_events("job", disposition="resumed")
    observe(accumulator, items[:2])
    failure = event("provider.failure", job_execution_id="job", error={"error_id": "origin"})
    observe(accumulator, [failure, failure, event("retry.scheduled")])
    observe(accumulator, call_events("retry-call", job="job"))
    observe(accumulator, items[2:] + items[2:])
    snapshot = accumulator.snapshot()
    assert snapshot["jobs"]["observed_job_executions"] == 1
    assert snapshot["jobs"]["jobs_with_provider_failure_attempts"] == 1
    assert snapshot["jobs"]["recovered_jobs"] == 1
    assert snapshot["jobs"]["completed_jobs"] == 1
    assert snapshot["jobs"]["failure_fraction"]["value"] == 0
    assert snapshot["retry_scheduled_events"] == 1


def test_missing_lifecycle_does_not_produce_an_apparently_valid_failure_fraction():
    accumulator = SummaryAccumulator()
    observe(
        accumulator,
        [
            event("job.start", job_execution_id="missing"),
            event("job.completed", job_execution_id="missing"),
            event("job.end", job_execution_id="missing"),
        ],
    )
    result = accumulator.snapshot()["jobs"]
    assert result["unknown_jobs"] == result["completed_jobs"] == 1
    assert not result["complete"]
    assert result["failure_fraction"]["value"] is None
    assert "missing_or_unknown_job_lifecycle" in result["failure_fraction"]["incomplete_reasons"]


def test_active_state_capacity_is_bounded_and_reported_beside_metrics():
    accumulator = SummaryAccumulator(max_active=3, max_recent=2)
    for number in range(100):
        accumulator.observe(event("job.start", job_execution_id=str(number)))
        accumulator.observe(call_events(str(number))[0])
    snapshot = accumulator.snapshot()
    assert snapshot["state"]["active_jobs"] == snapshot["state"]["active_calls"] == 3
    assert snapshot["state"]["capacity_rejections"] == 194
    assert not snapshot["jobs"]["complete"]
    assert not snapshot["provider_calls"]["complete"]
    assert (
        "active_job_capacity_exceeded" in snapshot["jobs"]["failure_fraction"]["incomplete_reasons"]
    )


def test_counter_call_union_exposes_missing_boundaries_and_deduplicates_recent_ends():
    accumulator = SummaryAccumulator()
    observe(accumulator, [call_events("start-only")[0], call_events("end-only")[1]])
    observe(accumulator, call_events("complete") + [call_events("complete")[1]])
    calls = accumulator.snapshot()["provider_calls"]
    assert calls["observed_calls"] == 3
    assert calls["observed_started_calls"] == calls["observed_finished_calls"] == 2
    assert calls["missing_start_calls"] == calls["missing_end_calls"] == 1
    assert not calls["complete"]


def test_final_counters_remain_complete_when_routine_details_are_truncated():
    accumulator = SummaryAccumulator()
    observe(accumulator, job_events("cached", disposition="cache_reused"))
    observe(accumulator, job_events("new"))
    observe(accumulator, call_events("call"))
    snapshot = accumulator.snapshot()
    retained = [
        event("run.start", run_id="fixture"),
        event(
            "run.end",
            status="completed",
            truncated=True,
            dropped_events=709,
            summary_counters=snapshot,
        ),
    ]
    summary = summarize_run(retained)
    assert summary["metrics_source"] == "final_prequeue_counters"
    assert summary["truncated"] and not summary["detail_integrity"]["complete"]
    assert summary["jobs"]["complete"]
    assert summary["jobs"]["cache_reused_jobs"] == 1
    assert summary["jobs"]["failure_fraction"]["denominator"] == 1
    assert summary["provider_calls"]["successful_calls"] == 1
    assert not summary["job_outcomes"] and not summary["call_timelines"]
    assert not summary["completed_stages_integrity"]["complete"]
    assert not summary["call_timelines_integrity"]["complete"]
    assert "retained_resource_sample_events" in summary["resource_samples_basis"]


def test_health_checkpoint_is_explicitly_partial_even_if_its_scopes_were_closed():
    accumulator = SummaryAccumulator()
    observe(accumulator, job_events("closed"))
    snapshot = accumulator.snapshot()
    summary = summarize_run(
        [event("run.start"), event("diagnostic.health", summary_counters=snapshot)]
    )
    assert summary["metrics_source"] == "partial_prequeue_checkpoint"
    assert not summary["jobs"]["complete"]
    assert not summary["provider_calls"]["complete"]
    assert summary["jobs"]["failure_fraction"]["value"] is None
    assert summary["jobs"]["as_of_elapsed_seconds"] == 1
    assert snapshot["jobs"]["complete"]  # Summarizing never mutates the stored checkpoint.


def test_legacy_drops_mark_denominators_incomplete_and_missing_calls_stay_visible():
    retained = [
        event("run.start"),
        *job_events("failed", outcome="request_error"),
        *call_events("failed-call", status="failed", job="failed"),
        call_events("missing-start")[1],
        call_events("missing-end")[0],
        event("run.end", status="failed", truncated=True, dropped_events=709),
    ]
    for item in retained:
        item["schema_version"] = 2
    summary = summarize_run(retained)
    assert summary["metrics_source"] == "retained_detail_events"
    assert summary["jobs"]["failure_fraction"]["numerator"] == 1
    assert summary["jobs"]["failure_fraction"]["denominator"] == 1
    assert summary["jobs"]["failure_fraction"]["observed_value"] == 1
    assert summary["jobs"]["failure_fraction"]["value"] is None
    calls = summary["provider_calls"]
    assert calls["observed_calls"] == 3
    assert calls["observed_finished_calls"] == 2
    assert calls["missing_start_calls"] == calls["missing_end_calls"] == 1
    assert len(summary["call_timelines"]) == 3
    assert not calls["complete"]


def test_source_error_ids_are_counted_once_across_repeated_wrappers():
    events = [
        event("run.start"),
        event("provider.failure", error={"error_id": "original", "categories": ["request_error"]}),
        event(
            "provider.failure",
            error={
                "error_id": "wrapper",
                "origin_error_ids": ["original"],
                "categories": ["request_error"],
            },
        ),
        event("run.end", status="failed"),
    ]
    assert summarize_run(events)["error_categories"] == {"request_error": 1}


def test_known_peer_cancellation_is_counted_when_job_closes():
    accumulator = SummaryAccumulator()
    items = job_events("peer", outcome="cancelled")
    items[2]["cancellation"] = {"source": "peer_failure", "cause_error_ids": ["original"]}
    observe(accumulator, items)
    snapshot = accumulator.snapshot()
    assert snapshot["complete"]
    assert snapshot["jobs"]["cancelled_peer_failure_jobs"] == 1
    assert snapshot["jobs"]["failure_fraction"]["denominator"] == 1
    assert snapshot["jobs"]["failure_fraction"]["numerator"] == 0


def test_summary_indexes_many_calls_in_a_constant_number_of_event_passes():
    class CountedEvents(list):
        visits = 0

        def __iter__(self):
            self.visits += len(self)
            return super().__iter__()

    events = CountedEvents([event("run.start")])
    for number in range(2000):
        identifier = str(number)
        events.extend(call_events(identifier))
        events.append(
            event("sdk.model.call_start", call_id=identifier, model_dispatch={"attempt_number": 1})
        )
    events.append(event("run.end", status="completed"))
    summary = summarize_run(events)
    assert summary["provider_calls"]["observed_calls"] == 2000
    assert summary["provider_calls"]["network_attempt_count"] is None
    assert len(summary["call_timelines"][0]["model_dispatch_observations"]) == 1
    assert events.visits < len(events) * 20


def test_source_error_counters_survive_lost_details_and_merge_categories_by_origin():
    accumulator = SummaryAccumulator()
    accumulator.observe(
        event("sdk.error", error={"error_id": "origin", "categories": ["request_error"]})
    )
    accumulator.observe(
        event(
            "provider.failure",
            error={
                "error_id": "wrapper",
                "origin_error_ids": ["origin"],
                "categories": ["request_error", "tls"],
            },
        )
    )
    counters = accumulator.snapshot()
    summary = summarize_run(
        [
            event("run.start"),
            event(
                "run.end",
                status="failed",
                truncated=True,
                dropped_events=2,
                summary_counters=counters,
            ),
        ]
    )
    assert summary["source_error_count"]["value"] == 1
    assert summary["source_error_count"]["complete"]
    assert summary["error_categories"] == {"request_error": 1, "tls": 1}
    assert summary["error_categories_integrity"]["complete"]


def test_source_error_identity_capacity_is_bounded_and_explicitly_incomplete():
    accumulator = SummaryAccumulator(max_error_ids=2)
    for number in range(100):
        accumulator.observe(
            event("sdk.error", error={"error_id": str(number), "categories": ["request_error"]})
        )
    counters = accumulator.snapshot()
    assert counters["state"]["source_error_identities"] == 2
    assert not counters["source_errors"]["complete"]
    summary = summarize_run(
        [event("run.start"), event("run.end", status="failed", summary_counters=counters)]
    )
    assert summary["source_error_count"]["value"] is None
    assert summary["source_error_count"]["observed_value"] == 2
    assert (
        "source_error_identity_capacity_exceeded"
        in summary["error_categories_integrity"]["incomplete_reasons"]
    )


def test_partial_origins_keep_only_a_marked_reliable_lower_bound():
    accumulator = SummaryAccumulator()
    accumulator.observe(
        event(
            "provider.failure",
            error={
                "error_id": "group",
                "origin_error_ids": ["one", "two"],
                "origin_identity_complete": False,
                "origin_identity_omitted_relations": 2,
                "categories": ["request_error"],
            },
        )
    )
    result = summarize_run(
        [
            event("run.start"),
            event("run.end", status="failed", summary_counters=accumulator.snapshot()),
        ]
    )
    assert result["source_error_count"]["value"] is None
    assert result["source_error_count"]["observed_value"] == 2
    assert "source_error_origins_incomplete" in result["source_error_count"]["incomplete_reasons"]


def test_unresolved_identity_is_not_counted_as_an_independent_source():
    accumulator = SummaryAccumulator()
    accumulator.observe(
        event("sdk.error", error={"error_id": "reliable", "categories": ["request_error"]})
    )
    for _ in range(3):
        accumulator.observe(
            event(
                "provider.failure",
                error={
                    "error_id": "unresolved",
                    "origin_error_ids": ["unresolved"],
                    "error_identity_complete": False,
                    "unresolved_error_id": "unresolved",
                    "categories": ["request_error"],
                },
            )
        )
    accumulator.observe(event("run.end", error_identity_complete=False))
    result = summarize_run(
        [
            event("run.start"),
            event(
                "run.end",
                status="failed",
                summary_counters=accumulator.snapshot(),
                error_identity_complete=False,
            ),
        ]
    )
    assert result["source_error_count"]["value"] is None
    assert result["source_error_count"]["observed_value"] == 1
    assert result["error_categories"] == {"request_error": 1}
    assert not result["error_categories_integrity"]["complete"]


def test_truncated_error_graph_affects_categories_but_complete_origins_still_count():
    accumulator = SummaryAccumulator()
    accumulator.observe(
        event(
            "provider.failure",
            error={
                "error_id": "wrapper",
                "origin_error_ids": ["origin"],
                "origin_identity_complete": True,
                "truncated": True,
                "omitted_relations": 1,
                "categories": ["request_error"],
            },
        )
    )
    result = summarize_run(
        [
            event("run.start"),
            event("run.end", status="failed", summary_counters=accumulator.snapshot()),
        ]
    )
    assert result["source_error_count"]["value"] == 1
    assert result["source_error_count"]["complete"]
    assert not result["error_categories_integrity"]["complete"]


def test_call_boundary_and_sdk_detail_completeness_are_distinct():
    summary = summarize_run(
        [
            event("run.start"),
            *call_events("complete"),
            call_events("unfinished")[0],
            event("run.end", status="failed"),
        ]
    )
    complete, unfinished = summary["call_timelines"]
    assert complete["detail_integrity"]["complete"]
    assert not complete["sdk_detail_integrity"]["complete"]
    assert not complete["sdk_detail_integrity"]["snapshot_observed"]
    assert not unfinished["detail_integrity"]["complete"]
    assert "missing_call_end" in unfinished["detail_integrity"]["incomplete_reasons"]
    assert not summary["call_timelines_integrity"]["complete"]


def test_ambiguous_sdk_sources_stay_incomplete_through_bridge_and_detail_fallback(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.infrastructure.diagnostics import diagnostics

    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    project = str(uuid4())
    message = "error sending request"
    with (
        diagnostics.diagnostic_run(tmp_path, project, str(uuid4())),
        diagnostics.operation("structured.call") as call,
    ):
        for _ in range(2):
            call.on_sdk_event(
                SimpleNamespace(
                    type="model.call_failure",
                    data=SimpleNamespace(
                        source="top_level",
                        error_type="CAPIError",
                        error_message=message,
                        provider_call_id=str(uuid4()),
                    ),
                )
            )
        call.on_sdk_event(
            SimpleNamespace(
                type="session.error",
                data=SimpleNamespace(error_type="CAPIError", message=message),
            )
        )
        bridge = Exception("Session error: " + message)
        diagnostics.record_failure(bridge, failure_origin="provider")
        diagnostics.record_failure(
            diagnostics.link_failure(RuntimeError("safe wrapper"), bridge),
            failure_origin="provider",
        )
    run = diagnostics.export_diagnostics(tmp_path, project)["runs"][0]
    assert run["source_error_count"]["value"] is None
    assert run["source_error_count"]["observed_value"] == 2
    assert not run["error_categories_integrity"]["complete"]
    providers = [item for item in run["events"] if item["event"] == "provider.failure"]
    assert len(providers) == 2
    assert all(
        item["error"]["source"]["model_failure_correlation"] == "ambiguous_message_no_shared_id"
        for item in providers
    )
    # Reconstruct solely from retained detail: the ambiguous SDK event and all
    # aggregate checkpoints can be absent, but the bridge still carries origin.
    details = [
        item
        for item in run["events"]
        if item["event"] not in ("sdk.error", "diagnostic.health", "run.end")
    ]
    details.append(event("run.end", status="failed"))
    fallback = summarize_run(details)
    assert fallback["source_error_count"]["value"] is None
    assert fallback["source_error_count"]["observed_value"] == 0
    assert (
        "source_error_correlation_ambiguous" in fallback["source_error_count"]["incomplete_reasons"]
    )
    assert not fallback["error_categories_integrity"]["complete"]
