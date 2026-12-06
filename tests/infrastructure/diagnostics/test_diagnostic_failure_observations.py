"""Repeated runtime failures are observations, not independent failed jobs."""

from app.infrastructure.diagnostics.diagnostic_summary import summarize_run


def item(name, **fields):
    return {"event": name, "schema_version": 3, "elapsed_seconds": 1, **fields}


def observed_run():
    events = [item("run.start")]
    for call, count, status in (("terminal", 6, "failed"), ("recovered", 1, "completed")):
        base = {"operation": "send_and_wait", "operation_id": call + "-send", "call_id": call}
        events.append(item("operation.start", **base))
        for index in range(count):
            events.append(
                item(
                    "sdk.error",
                    call_id=call,
                    error={
                        "error_id": f"{call}-{index}",
                        "source": {"event": "model.call_failure"},
                    },
                )
            )
        if status == "failed":
            failure = {"error_id": "session-error", "source": {"event": "session.error"}}
            events.append(item("sdk.error", call_id=call, error=failure))
            events.extend(item("provider.failure", call_id=call, error=failure) for _ in range(2))
        events.append(
            item(
                "operation.end",
                status=status,
                **base,
                **({"error": failure} if status == "failed" else {}),
            )
        )
        events.append(
            item(
                "operation.end",
                operation="structured.call",
                operation_id=call,
                call_id=call,
                status=status,
                sdk={"event_counts": {"model.call_failure": count}},
            )
        )
    events.append(item("run.end", status="failed", sdk_trace={"seen": {"model.call_failure": 7}}))
    return events


def test_runtime_repetition_recovery_and_wrapper_propagation_have_different_denominators():
    summary = summarize_run(observed_run())
    observed = summary["sdk_failure_observations"]
    assert observed["model_failure_events"] == 7
    assert observed["session_error_events"] == 1
    assert observed["model_failure_events_integrity"]["complete"]
    assert observed["affected_calls"]["observed_calls"] == 2
    assert observed["affected_calls"]["eventually_successful_calls"] == 1
    assert observed["affected_calls"]["failed_calls"] == 1
    assert observed["affected_calls"]["complete"]
    assert observed["network_attempt_count"] is None
    assert observed["independent_root_cause_count"] is None
    assert summary["source_error_count"]["value"] == 8
    assert "not_independent" in summary["source_error_count"]["meaning"]
    assert summary["provider_calls"]["failed_calls"] == 1


def test_final_sdk_counters_survive_lost_details_but_call_attribution_is_incomplete():
    events = observed_run()
    events = [
        e for e in events if not (e["event"] == "sdk.error" and e.get("call_id") == "terminal")
    ]
    events[-1]["truncated"] = True
    observed = summarize_run(events)["sdk_failure_observations"]
    assert observed["model_failure_events"] == 7
    assert observed["model_failure_events_integrity"]["complete"]
    assert observed["affected_calls"]["observed_calls"] == 2  # surviving SDK snapshots
    assert not observed["affected_calls"]["complete"]
    assert "model_failure_details_missing" in observed["affected_calls"]["incomplete_reasons"]
    assert not observed["session_error_events_integrity"]["complete"]


def test_partial_run_and_missing_call_boundary_never_look_complete():
    events = observed_run()[:-1]
    events.append(item("sdk.error", error={"source": {"event": "model.call_failure"}}))
    observed = summarize_run(events)["sdk_failure_observations"]
    assert observed["model_failure_events"] == 8
    assert not observed["model_failure_events_integrity"]["complete"]
    assert observed["affected_calls"]["unmatched_failure_events"] == 1
    assert not observed["affected_calls"]["complete"]
