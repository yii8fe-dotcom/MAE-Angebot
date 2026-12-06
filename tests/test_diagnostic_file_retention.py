"""A long successful prefix must not crowd the late failure and its call out."""

import json
from collections import Counter
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.infrastructure.diagnostics import diagnostic_storage as storage
from app.infrastructure.diagnostics import diagnostics as diagnostic


@pytest.fixture(autouse=True)
def quiet_resources(monkeypatch):
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    assert storage.flush(10)
    yield
    assert storage.flush(10)


def routine_prefix(run, count):
    for number in range(count):
        run._write("routine.detail", {"safe_fixture": "x" * 600, "count": number})
        if number % 24 == 0:
            assert storage.flush(5)


def test_multiple_file_rotations_keep_active_call_late_validation_and_peer_trigger(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(diagnostic, "MAX_RUN_BYTES", 96 * 1024)
    project = str(uuid4())
    context = {"job_id": "reference:fixture", "job_execution_id": str(uuid4())}
    call, wait = str(uuid4()), str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
        run._write("job.start", context)
        run._write("job.lifecycle", {**context, "disposition": "new"})
        run._write(
            "operation.start",
            {**context, "call_id": call, "operation_id": call, "operation": "structured.call"},
        )
        run._write(
            "operation.start",
            {
                **context,
                "call_id": call,
                "operation_id": wait,
                "operation": "send_and_wait",
                "timeout_seconds": 600,
            },
        )
        routine_prefix(run, 360)
        run._write(
            "operation.end",
            {
                **context,
                "call_id": call,
                "operation_id": wait,
                "operation": "send_and_wait",
                "status": "completed",
                "duration_seconds": 188,
            },
        )
        run._write(
            "operation.end",
            {
                **context,
                "call_id": call,
                "operation_id": call,
                "operation": "structured.call",
                "status": "completed",
                "duration_seconds": 188,
            },
        )
        error = diagnostic.error_evidence(ValueError("synthetic validation failure"))
        run._write("validation.error", {**context, "error": error})
        run._write(
            "validation.capture",
            {**context, "status": "disabled", "capture_id": str(uuid4()), "response_bytes": 100},
        )
        run._write("job.error", {**context, "error": error})
        run._write("job.end", context)
        for number in range(3):
            run._write(
                "cancellation.trigger",
                {
                    "job_execution_id": str(uuid4()),
                    "cancellation": {"source": "peer_failure", "cause_error_id": error["error_id"]},
                    "pool_item_index": 576 + number,
                },
            )
        run._write("pool.failed", {"failed_count": 1, "completed_count": 0, "not_started_count": 1})
        diagnostic.record("run.error", error=ValueError("synthetic final wrapper"))
        diagnostic.record("run.result", status="failed")
    assert storage.flush(10)
    result = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    events = result["events"]
    assert run.path.stat().st_size <= diagnostic.MAX_RUN_BYTES
    assert not run.path.with_suffix(".pending").exists()
    assert run.file_compactions >= 3
    assert events[0]["event"] == "run.start" and events[-1]["event"] == "run.end"
    assert any(e["event"] == "pool.failed" for e in events)
    assert any(e["event"] == "validation.capture" for e in events)
    assert sum(e["event"] == "cancellation.trigger" for e in events) == 3
    assert {e["event"] for e in events if e.get("operation_id") == wait} == {
        "operation.start",
        "operation.end",
    }
    assert result["provider_calls"]["complete"]
    assert result["provider_calls"]["successful_calls"] == 1
    timeline = next(t for t in result["call_timelines"] if t["call_id"] == call)
    assert timeline["boundaries"] == {"start_observed": True, "end_observed": True}
    queue = events[-1]["queue"]
    assert queue["critical_dropped_by_type"] == {}
    assert queue["file_retention"]["context_events_not_retained"] == 0
    assert queue["persisted_events_by_type"] == Counter(e["event"] for e in events)
    assert sum(queue["dropped_by_type"].values()) + len(events) == events[-1]["event_seq"]
    assert result["detail_integrity"]["complete"] is False
    assert any(e["event"] == "routine.detail" and e["count"] == 359 for e in events)
    assert all(a["event_seq"] < b["event_seq"] for a, b in pairwise(events))


def test_atomic_rotation_failure_keeps_readable_prefix_and_final_uncertainty(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostic, "MAX_RUN_BYTES", 96 * 1024)
    project = str(uuid4())
    original_replace = Path.replace
    failed = []

    def fail_once(path, target):
        if path.suffix == ".pending" and not failed:
            failed.append(True)
            raise PermissionError("synthetic blocked atomic replacement")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_once)
    with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
        routine_prefix(run, 240)
        diagnostic.record("run.result", status="completed")
    assert storage.flush(10)
    result = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    assert failed == [True]
    assert result["status"] == "completed"
    assert result["events"][-1]["event"] == "run.end"
    assert result["queue"]["write_unconfirmed_by_type"]
    assert result["detail_integrity"]["complete"] is False
    assert not run.path.with_suffix(".pending").exists()
    assert run.path.stat().st_size <= diagnostic.MAX_RUN_BYTES


def test_near_exact_limit_accounts_for_write_time_drop_metadata_before_critical_append(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(diagnostic, "MAX_RUN_BYTES", 96 * 1024)
    project = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
        assert storage.flush(5)
        # Construct a valid prefix whose remaining allowance fits the source
        # event itself, but not dropped_events_before added by the writer.
        filler = run._item("routine.detail", {"safe_fixture": ""})
        source = run._item(
            "provider.failure", {"error": diagnostic.error_evidence(ConnectionResetError())}
        )
        prefix = run.path.read_bytes()
        limit = diagnostic.MAX_RUN_BYTES - diagnostic.MAX_RUN_BYTES // 4
        padding = (
            limit
            - len(prefix)
            - len(storage.encoded_event(filler))
            - len(storage.encoded_event(source))
            - 4
        )
        assert padding > 0
        filler["safe_fixture"] = "x" * padding
        raw = prefix + storage.encoded_event(filler)
        with run.path.open("wb") as target:
            target.write(raw)
        run.bytes_written = len(raw)
        run.persisted_events["routine.detail"] += 1
        run.file_dropped["earlier.routine"] += 1
        run._persist_batch([source])
        assert run.file_compactions == 1
        observed, malformed = storage.read_events(run.path, diagnostic.MAX_RUN_BYTES)
        assert not malformed
        assert any(e["event_seq"] == source["event_seq"] for e in observed)
        assert run.file_critical_dropped["provider.failure"] == 0


def test_non_sdk_operations_omit_empty_snapshot_but_callback_owner_keeps_evidence(tmp_path):
    project = str(uuid4())
    with (
        diagnostic.diagnostic_run(tmp_path, project, str(uuid4())),
        diagnostic.operation("structured.call") as call,
    ):
        call.on_sdk_event(SimpleNamespace(type="session.idle", data=SimpleNamespace()))
        with diagnostic.operation("send_and_wait", timeout_seconds=600):
            pass
    result = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    ends = {e["operation"]: e for e in result["events"] if e["event"] == "operation.end"}
    assert "sdk" not in ends["send_and_wait"]
    assert ends["send_and_wait"]["sdk_events_observed"] is False
    assert ends["structured.call"]["sdk"]["event_counts"] == {"session.idle": 1}
    assert result["call_timelines"][0]["sdk_timing_relative_to_call_start"]["event_counts"] == {
        "session.idle": 1
    }


def test_retention_reports_context_and_critical_pressure_without_exceeding_bound():
    source = [{"event": "run.start", "event_seq": 1}]
    source += [
        {"event": "operation.start", "operation_id": str(i), "event_seq": i + 2} for i in range(300)
    ]
    source += [
        {
            "event": "sdk.error",
            "error": {"error_id": str(i)},
            "event_seq": i + 302,
            "safe_fixture": "x" * 1200,
        }
        for i in range(100)
    ]
    source.append({"event": "run.end", "event_seq": 402})
    retained, omitted, critical, context = storage.retain_recent_events(
        source, 16 * 1024, diagnostic._event_priority
    )
    assert sum(len(storage.encoded_event(e)) for e in retained) <= 16 * 1024
    assert retained[0]["event"] == "run.start" and retained[-1]["event"] == "run.end"
    assert critical["sdk.error"] > 0
    assert context["context_limit_hits"] == 172
    assert context["context_events_not_retained"] >= 0
    assert len(retained) + sum(omitted.values()) == len(source)
    assert json.loads(storage.encoded_event(retained[-1]))["event"] == "run.end"
