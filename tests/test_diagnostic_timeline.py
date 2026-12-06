"""Offline forensic cases: timing, causality, recovery and bounded durable history."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.infrastructure.diagnostics import diagnostic_storage as storage
from app.infrastructure.diagnostics import diagnostics as diagnostic

PRIVATE = "private_document_content_never_export"


def drain_writer():
    deadline = time.perf_counter() + 10
    while not storage.flush(timeout=0.1):
        assert time.perf_counter() < deadline, "diagnostic writer did not drain"
        time.sleep(0.005)


@pytest.fixture(autouse=True)
def isolated_resources(monkeypatch):
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    drain_writer()
    yield
    drain_writer()


def export(tmp_path, project):
    drain_writer()
    result = diagnostic.export_diagnostics(tmp_path, project)
    assert PRIVATE not in json.dumps(result)
    return result


def event(kind, **data):
    return SimpleNamespace(type=kind, data=SimpleNamespace(**data))


def test_189_second_transport_failure_is_not_600_second_application_deadline(tmp_path, monkeypatch):
    project = str(uuid4())
    clock = [100.0]
    monkeypatch.setattr(diagnostic.time, "monotonic", lambda: clock[0])
    message = "TLS handshake failed"
    with (
        pytest.raises(Exception, match="Session error"),
        diagnostic.diagnostic_run(tmp_path, project, str(uuid4()), model="fixture"),
        diagnostic.job_scope("mapping:fixture", str(uuid4()), job_attempt=3, retry_attempt=1),
        diagnostic.operation("structured.call") as call,
    ):
        diagnostic.record("job.lifecycle", disposition="resumed", prior_attempts=2)
        with diagnostic.operation("session.create"):
            clock[0] = 101.5
        try:
            with diagnostic.operation("send_and_wait", timeout_seconds=600):
                clock[0] = 102.0
                call.on_sdk_event(event("session.usage_info"))
                clock[0] = 103.0
                call.on_sdk_event(event("assistant.message_delta", delta_content=""))
                clock[0] = 110.0
                call.on_sdk_event(event("assistant.message_delta", delta_content=PRIVATE))
                clock[0] = 290.5
                call.on_sdk_event(event("session.error", message=message, error_type="tls"))
                raise Exception("Session error: " + message)  # noqa: TRY002 — exact SDK bridge
        except Exception as error:
            diagnostic.record_failure(error, failure_origin="provider")
            with diagnostic.operation("session.abort", timeout_seconds=5):
                clock[0] = 291.0
            with diagnostic.operation("session.disconnect", timeout_seconds=5):
                clock[0] = 292.5
            diagnostic.record("job.error", error=error)
            raise

    run = export(tmp_path, project)["runs"][0]
    assert run["status"] == "failed"
    timeline = run["call_timelines"][0]
    assert timeline["duration_seconds"] == 189.0
    assert timeline["configured_timeout_seconds"] == 600
    assert timeline["timeout"]["observed_expiry"] is False
    assert timeline["timeout"]["transport_timeout_seconds"] is None
    assert timeline["timeout"]["scope"] == "idle_wait_after_send_returns"
    assert timeline["sdk_timing_relative_to_call_start"]["first_event_seconds"] == 2.0
    assert timeline["sdk_timing_relative_to_call_start"]["first_content_seconds"] == 10.0
    phases = {phase["operation"]: phase for phase in timeline["phases"]}
    assert phases["session.create"]["duration_seconds"] == 1.5
    assert phases["session.abort"]["duration_seconds"] == 0.5
    assert phases["session.disconnect"]["duration_seconds"] == 1.5
    assert timeline["job_attempt"] == 3 and timeline["retry_attempt"] == 1
    assert "tls" in timeline["categories"]
    assert run["provider_calls"]["network_attempt_count"] is None


def test_sdk_exception_bridge_shares_identity_only_with_same_parallel_call(tmp_path):
    project = str(uuid4())
    message = "TLS handshake failed"

    async def call_one(number):
        with (
            diagnostic.job_scope(f"mapping:{number}", str(uuid4())),
            diagnostic.operation("structured.call") as call,
        ):
            call.on_sdk_event(event("session.error", message=message, error_type="tls"))
            await asyncio.sleep(0)
            diagnostic.record_failure(
                Exception("Session error: " + message), failure_origin="provider"
            )

    async def scenario():
        with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())):
            await asyncio.gather(call_one(0), call_one(1))

    asyncio.run(scenario())
    events = export(tmp_path, project)["runs"][0]["events"]
    sdk = {
        entry["call_id"]: entry["error"]["error_id"]
        for entry in events
        if entry["event"] == "sdk.error"
    }
    provider = {
        entry["call_id"]: entry["error"]["error_id"]
        for entry in events
        if entry["event"] == "provider.failure"
    }
    assert len(sdk) == 2
    assert len(set(sdk.values())) == 2
    assert provider == sdk


def test_sdk_heartbeat_and_turn_retry_are_not_claimed_as_network_retries(tmp_path):
    project = str(uuid4())
    with (
        diagnostic.diagnostic_run(tmp_path, project, str(uuid4())),
        diagnostic.operation("structured.call") as call,
        diagnostic.operation("send_and_wait", timeout_seconds=600),
    ):
        for _ in range(12):
            call.on_sdk_event(event("session.usage_info"))
        call.on_sdk_event(event("assistant.turn_retry", reason="temporary failure"))
        call.on_sdk_event(event("session.idle"))
    run = export(tmp_path, project)["runs"][0]
    assert run["provider_calls"]["observed_finished_calls"] == 1
    assert run["provider_calls"]["network_attempt_count"] is None
    sdk = run["call_timelines"][0]["sdk_timing_relative_to_call_start"]
    assert sdk["event_counts"]["session.usage_info"] == 12
    assert sdk["event_counts"]["assistant.turn_retry"] == 1
    assert sdk["network_attempts"] == "not_observable"
    retries = [entry for entry in run["events"] if entry["event"] == "sdk.turn_retry"]
    assert len(retries) == 1
    assert retries[0]["observed_scope"] == "additional_model_inference_attempt_not_network_retry"
    assert retries[0]["backoff_seconds"] is None
    assert not any(entry["event"] == "retry.scheduled" for entry in run["events"])


def test_recovered_provider_failure_does_not_inflate_final_job_failure_fraction(tmp_path):
    project = str(uuid4())
    with (
        diagnostic.diagnostic_run(tmp_path, project, str(uuid4())),
        diagnostic.job_scope("mapping:fixture", str(uuid4())),
    ):
        diagnostic.record("job.lifecycle", disposition="new", prior_attempts=0)
        diagnostic.record_failure(TimeoutError("socket timed out"), failure_origin="provider")
        diagnostic.record("retry.scheduled", retry_attempt=1, delay_seconds=0.5)
        diagnostic.record("job.completed", job_attempt=2)
        diagnostic.record("run.result", status="completed")
    run = export(tmp_path, project)["runs"][0]
    assert run["status"] == "completed"
    jobs = run["jobs"]
    assert jobs["jobs_with_provider_failure_attempts"] == 1
    assert jobs["recovered_jobs"] == jobs["completed_jobs"] == 1
    assert jobs.get("independently_failed_jobs", 0) == 0
    assert jobs["failure_fraction"]["numerator"] == 0
    assert jobs["failure_fraction"]["denominator"] == 1
    assert jobs["failure_fraction"]["value"] == 0


def test_detail_rotation_retains_successful_compact_history_and_denominators(tmp_path):
    project = str(uuid4())
    count = diagnostic.MAX_RUNS + 3
    for number in range(count):
        with (
            diagnostic.diagnostic_run(tmp_path, project, str(uuid4())),
            diagnostic.job_scope(f"mapping:{number}", str(uuid4())),
        ):
            diagnostic.record("job.lifecycle", disposition="new", prior_attempts=0)
            diagnostic.record("job.completed", job_attempt=1)
            diagnostic.record("run.result", status="completed")
    report = export(tmp_path, project)
    assert not report["issues"]
    assert len(report["runs"]) == diagnostic.MAX_RUNS
    assert len(report["history"]) == count
    assert all(run["status"] == "completed" for run in report["history"])
    assert sum(run["jobs"]["failure_fraction"]["denominator"] for run in report["history"]) == count
    assert report["retention"]["detail_runs_removed"] == 3
    assert report["retention"]["discarded_summaries"] == 0
    assert len(list((tmp_path / "diagnostics" / project).glob("*.jsonl"))) == diagnostic.MAX_RUNS


def test_blocked_writer_coalesces_routine_and_preserves_error_and_terminal(tmp_path):
    project = str(uuid4())
    entered = threading.Event()
    release = threading.Event()

    def blocked_writer():
        entered.set()
        release.wait(timeout=5)

    try:
        with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
            assert storage.flush(timeout=10)
            assert storage.submit(blocked_writer)
            assert entered.wait(timeout=2)
            started = time.perf_counter()
            for number in range(600):
                diagnostic.record("provider.progress", count=number)
            diagnostic.record_failure(TimeoutError("socket timed out"), failure_origin="provider")
            assert time.perf_counter() - started < 2
            assert not release.is_set()
        assert run.truncated
        assert run.buffer.snapshot()["coalesced_by_type"]["provider.progress"] > 0
        assert run.path in diagnostic._active_paths
    finally:
        release.set()
    report = export(tmp_path, project)
    assert "diagnostic_details_coalesced" in report["issues"]
    assert "terminal_record_not_persisted" not in report["issues"]
    current = report["runs"][0]
    assert current["status"] == "completed"
    assert current["truncated"]
    assert any(e["event"] == "provider.failure" for e in current["events"])
    assert current["events"][-1]["event"] == "run.end"
    assert current["events"][-1]["queue"]["critical_dropped_by_type"] == {}


def test_partial_jsonl_tail_preserves_committed_events_and_marks_truncation(tmp_path):
    project = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
        diagnostic.record("checkpoint", count=4)
        diagnostic.record("run.result", status="completed")
    assert storage.flush(timeout=10)
    with run.path.open("ab") as output:
        output.write(b'{"schema_version":2,"event":')
    result = export(tmp_path, project)["runs"][0]
    assert result["status"] == "completed"
    assert result["truncated"]
    assert any(entry["event"] == "checkpoint" and entry["count"] == 4 for entry in result["events"])


def test_hard_process_exit_keeps_committed_timeline_as_unfinished(tmp_path):
    project = str(uuid4())
    program = """
import os
import sys
from pathlib import Path
from app.infrastructure.diagnostics import diagnostics as diagnostic
from app.infrastructure.diagnostics import diagnostic_storage as storage
with diagnostic.diagnostic_run(Path(sys.argv[1]), sys.argv[2], 'hard-exit'):
    with diagnostic.operation('send_and_wait', timeout_seconds=600):
        diagnostic.record('checkpoint', count=7)
        if not storage.flush(timeout=10):
            raise RuntimeError('diagnostic flush failed')
        os._exit(17)
"""
    completed = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), project],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "MAE_DIAGNOSTICS_RESOURCES": "0"},
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 17, completed.stderr.decode(errors="replace")
    run = export(tmp_path, project)["runs"][0]
    assert run["status"] == "unfinished"
    assert run["ended_at"] is None
    assert any(entry["event"] == "checkpoint" and entry["count"] == 7 for entry in run["events"])
    assert run["unfinished_operations"][0]["operation"] == "send_and_wait"
    assert not any(entry["event"] == "run.end" for entry in run["events"])
