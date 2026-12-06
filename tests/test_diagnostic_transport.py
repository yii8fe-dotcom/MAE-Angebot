"""Observe SDK dispatches without turning usage events into HTTP attempts."""

import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.infrastructure.diagnostics import diagnostics
from app.infrastructure.diagnostics.diagnostic_transport import (
    SDKTrace,
    model_event_metadata,
    trace_options,
)


def test_configuration_has_hard_limits_and_defaults_to_disabled():
    assert not trace_options({})["enabled"]
    options = trace_options(
        {
            "MAE_DIAGNOSTICS_SDK_TRACE": "1",
            "MAE_DIAGNOSTICS_SDK_TRACE_SECONDS": "999999",
            "MAE_DIAGNOSTICS_SDK_TRACE_EVENTS": "999999",
        }
    )
    assert options["enabled"]
    assert options["max_seconds"] == 1800 and options["max_events"] == 1024
    assert options["max_bytes"] == 256 * 1024
    assert options["runtime_log_level"] == "none"


def test_metadata_has_observed_dispatch_duration_not_invented_network_timing():
    result = model_event_metadata(
        SimpleNamespace(
            turn_id=str(uuid4()),
            outcome="error",
            dispatch_duration=timedelta(seconds=188),
            duration=timedelta(seconds=187),
            prompt="PRIVATE_DOCUMENT",
            content="PRIVATE_RESPONSE",
            transport="http",
            failure_kind="transport",
        )
    )
    assert result["dispatch_duration_seconds"] == 188
    assert result["duration_seconds"] == 187
    assert result["network_attempt_count"] is None
    assert result["observed_transport_timeout"] is None
    assert "PRIVATE" not in json.dumps(result)


def test_duration_event_and_memory_limits_leave_terminal_failure_enabled():
    options = {**trace_options({}), "enabled": True, "max_events": 2, "max_seconds": 5}
    trace = SDKTrace(started=0, options=options)
    assert trace.observe("model.call_start", {}, now=0)
    assert trace.observe("model.call_finished", {}, now=2)
    assert not trace.observe("model.call_start", {}, now=3)
    assert trace.snapshot()["stop_reason"] == "event_limit"
    assert not trace.observe("model.call_finished", {}, now=7)
    assert trace.snapshot()["stop_reason"] == "duration_limit"
    assert trace.observe("model.call_failure", {}, now=188)
    for _ in range(10000):
        trace.observe("assistant.usage", {}, now=0)
    assert sum(trace.seen.values()) == 5
    assert trace.snapshot()["network_attempts"] == "not_observable"
    bounded = SDKTrace(started=0, options={**options, "max_events": 1024})
    for _ in range(1000):
        bounded.observe("model.call_start", {}, now=0)
    assert bounded.bytes <= options["max_bytes"]
    assert bounded.stop_reason == "byte_limit"


def test_public_model_errors_and_session_bridge_share_one_incident(tmp_path, monkeypatch):
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    monkeypatch.setenv("MAE_DIAGNOSTICS_SDK_TRACE", "1")
    project, provider_id, turn_id = str(uuid4()), str(uuid4()), str(uuid4())
    with (
        diagnostics.diagnostic_run(tmp_path, project, "trace"),
        diagnostics.operation("structured.call") as call,
    ):
        call.on_sdk_event(
            SimpleNamespace(type="model.call_start", data=SimpleNamespace(turn_id=turn_id))
        )
        call.on_sdk_event(
            SimpleNamespace(
                type="model.call_failure",
                data=SimpleNamespace(
                    source="top_level",
                    error_type="CAPIError",
                    error_message="error sending request",
                    provider_call_id=provider_id,
                    transport="http",
                    failure_kind="transport",
                    duration=timedelta(seconds=188),
                ),
            )
        )
        call.on_sdk_event(
            SimpleNamespace(
                type="session.error",
                data=SimpleNamespace(
                    error_type="CAPIError",
                    message="error sending request",
                    provider_call_id=provider_id,
                ),
            )
        )
        call.on_sdk_event(
            SimpleNamespace(
                type="model.call_finished",
                data=SimpleNamespace(
                    turn_id=turn_id, outcome="error", dispatch_duration=timedelta(seconds=188)
                ),
            )
        )
        assert call.sdk_errors[0]["error_id"] == call.sdk_errors[1]["error_id"]
        snapshot = call.sdk_snapshot()["model_diagnostics"]
        assert snapshot["seen"] == {
            "model.call_start": 1,
            "model.call_failure": 1,
            "model.call_finished": 1,
        }
    run = diagnostics.export_diagnostics(tmp_path, project)["runs"][0]
    errors = [event for event in run["events"] if event["event"] == "sdk.error"]
    assert len(errors) == 2
    assert errors[0]["error"]["source"]["event"] == "model.call_failure"
    assert errors[0]["model_dispatch"]["duration_seconds"] == 188
    assert errors[0]["call_id"] == errors[1]["call_id"]
    assert any(event["event"] == "sdk.model.call_finished" for event in run["events"])


def test_disabled_trace_still_observes_model_failure_without_dispatch_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    monkeypatch.setenv("MAE_DIAGNOSTICS_SDK_TRACE", "0")
    project = str(uuid4())
    with (
        diagnostics.diagnostic_run(tmp_path, project, "normal"),
        diagnostics.operation("structured.call") as call,
    ):
        for name in ("model.call_start", "model.call_finished", "assistant.usage"):
            call.on_sdk_event(SimpleNamespace(type=name, data=SimpleNamespace()))
        call.on_sdk_event(
            SimpleNamespace(
                type="model.call_failure",
                data=SimpleNamespace(
                    source="top_level",
                    error_type="CAPIError",
                    error_message="error sending request",
                ),
            )
        )
    run = diagnostics.export_diagnostics(tmp_path, project)["runs"][0]
    assert any(event["event"] == "sdk.error" for event in run["events"])
    assert not any(event["event"].startswith("sdk.model.") for event in run["events"])


def test_trace_budget_is_shared_across_calls_and_never_allocates_event_buffers(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    monkeypatch.setenv("MAE_DIAGNOSTICS_SDK_TRACE", "1")
    monkeypatch.setenv("MAE_DIAGNOSTICS_SDK_TRACE_EVENTS", "1")
    with diagnostics.diagnostic_run(tmp_path, str(uuid4()), "bounded") as run:
        for _ in range(3):
            with diagnostics.operation("structured.call") as call:
                call.on_sdk_event(
                    SimpleNamespace(
                        type="model.call_start", data=SimpleNamespace(turn_id=str(uuid4()))
                    )
                )
        assert run._sdk_trace.events == 1
        assert run._sdk_trace.snapshot()["suppressed_detail_events"] == {"model.call_start": 2}


def test_distinct_provider_ids_cannot_merge_through_shared_service_id():
    call = diagnostics.Operation("structured.call", {})
    service = str(uuid4())
    for _ in range(2):
        call.on_sdk_event(
            SimpleNamespace(
                type="model.call_failure",
                data=SimpleNamespace(
                    source="top_level",
                    error_type="CAPIError",
                    error_message="error sending request",
                    provider_call_id=str(uuid4()),
                    service_request_id=service,
                ),
            )
        )
    assert len(call.sdk_errors) == 2
    assert call.sdk_errors[0]["error_id"] != call.sdk_errors[1]["error_id"]


def test_ambiguous_model_messages_are_not_linked_without_shared_id():
    call = diagnostics.Operation("structured.call", {})
    message = "error sending request"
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
            data=SimpleNamespace(
                error_type="CAPIError",
                message=message,
            ),
        )
    )
    assert len({error["error_id"] for error in call.sdk_errors}) == 3
    assert (
        call.sdk_errors[-1]["source"]["model_failure_correlation"]
        == "ambiguous_message_no_shared_id"
    )


def test_message_fallback_does_not_cross_observed_model_dispatches():
    call = diagnostics.Operation("structured.call", {})
    message = "error sending request"
    call.on_sdk_event(
        SimpleNamespace(
            type="model.call_failure",
            data=SimpleNamespace(
                source="top_level",
                error_type="CAPIError",
                error_message=message,
            ),
        )
    )
    call.on_sdk_event(
        SimpleNamespace(type="model.call_start", data=SimpleNamespace(turn_id=str(uuid4())))
    )
    call.on_sdk_event(
        SimpleNamespace(
            type="session.error", data=SimpleNamespace(error_type="CAPIError", message=message)
        )
    )
    assert call.sdk_errors[0]["error_id"] != call.sdk_errors[1]["error_id"]


def test_bounded_sdk_bridge_refreshes_existing_message_after_table_fills():
    call = diagnostics.Operation("structured.call", {})
    message = "error sending request"
    digest = hashlib.sha256(message.encode()).hexdigest()
    call.sdk_identities = {str(index): str(uuid4()) for index in range(31)}
    previous = call.sdk_identities[digest] = str(uuid4())
    call.on_sdk_event(
        SimpleNamespace(
            type="session.error", data=SimpleNamespace(error_type="CAPIError", message=message)
        )
    )
    assert len(call.sdk_identities) == 32
    assert call.sdk_identities[digest] != previous
    assert call.sdk_identities[digest] == call.sdk_errors[-1]["error_id"]
