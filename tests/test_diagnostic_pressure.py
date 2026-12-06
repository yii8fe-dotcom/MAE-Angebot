"""Cache bursts and slow disks must not erase the explanation of a failed run."""

import asyncio
import json
import threading
from collections import Counter
from pathlib import Path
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


def test_cache_burst_keeps_exact_populations_and_failure_with_bounded_batched_writer(
    tmp_path, monkeypatch
):
    project = str(uuid4())
    blocked, release = threading.Event(), threading.Event()
    opens = []
    original_open = Path.open

    def count_open(path, *args, **kwargs):
        if path.suffix == ".jsonl" and args and args[0] == "ab":
            opens.append(path)
        return original_open(path, *args, **kwargs)

    def wait_for_disk():
        blocked.set()
        release.wait(20)

    monkeypatch.setattr(Path, "open", count_open)
    try:
        assert storage.submit(wait_for_disk)
        assert blocked.wait(2)
        with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
            for number in range(5000):
                with diagnostic.job_scope(f"mapping:{number}", str(uuid4())):
                    diagnostic.record("job.enqueued", queue_kind="worker")
                    diagnostic.record("job.acquired", queue_kind="worker", wait_seconds=0)
                    diagnostic.record("job.lifecycle", disposition="cache_reused")
            for number in range(4):
                with diagnostic.job_scope(f"fresh:{number}", str(uuid4())):
                    diagnostic.record("job.lifecycle", disposition="new")
                    try:
                        with (
                            diagnostic.operation("structured.call"),
                            diagnostic.operation("send_and_wait", timeout_seconds=600),
                        ):
                            if number == 3:
                                raise RuntimeError("error sending request")
                        diagnostic.record("job.completed")
                    except RuntimeError as error:
                        diagnostic.record_failure(error, failure_origin="provider")
                        diagnostic.record("job.error", error=error)
            diagnostic.record("run.result", status="failed")
            health = run.buffer.snapshot()
            assert health["buffered_events"] <= health["capacity"]
            assert health["high_watermark_bytes"] <= health["max_buffer_bytes"]
            assert health["critical_dropped_by_type"] == {}
        assert not release.is_set(), "the producer must not wait for a blocked disk"
    finally:
        release.set()
    assert storage.flush(20)
    exported = diagnostic.export_diagnostics(tmp_path, project)
    result = exported["runs"][0]
    final = result["events"][-1]
    assert final["event"] == "run.end" and result["status"] == "failed"
    assert result["jobs"]["cache_reused_jobs"] == 5000
    assert result["jobs"]["new_jobs"] == 4
    assert result["jobs"]["observed_job_executions"] == 5004
    assert result["jobs"]["failure_fraction"]["value"] == 0.25
    assert result["jobs"]["failure_fraction"]["complete"]
    assert result["provider_calls"]["observed_finished_calls"] == 4
    assert result["provider_calls"]["failed_calls"] == 1
    assert result["provider_calls"]["complete"]
    assert (
        sum(e["event"] == "job.end" and e.get("disposition") == "new" for e in result["events"])
        == 4
    )
    assert final["queue"]["coalesced_by_type"]["job.lifecycle"] > 4000
    assert final["queue"]["critical_dropped_by_type"] == {}
    assert any(e["event"] == "provider.failure" for e in result["events"])
    assert (
        Counter(e["event"] for e in result["events"]) == final["queue"]["persisted_events_by_type"]
    )
    assert len(opens) < len(result["events"]) / 4
    assert len(json.dumps(final["summary_counters"])) < 8192


def test_source_error_storm_reports_its_limit_but_retains_first_error_and_run_end(tmp_path):
    project = str(uuid4())
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        release.wait(10)

    first = None
    try:
        assert storage.submit(blocked)
        assert entered.wait(2)
        with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())):
            for number in range(200):
                identifier = diagnostic.record_failure(
                    RuntimeError("connection reset"), failure_origin="provider"
                )
                first = first or identifier
            diagnostic.record("run.result", status="failed")
    finally:
        release.set()
    result = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    assert result["events"][-1]["event"] == "run.end"
    assert result["events"][-1]["queue"]["critical_dropped_by_type"]["provider.failure"] > 0
    assert any(e.get("error_id") == first for e in result["events"])
    assert result["status"] == "failed"


def test_cumulative_health_replaces_pending_snapshot_without_consuming_completion_slots():
    entered, release = threading.Event(), threading.Event()
    received = []

    def blocked():
        entered.set()
        release.wait(10)

    buffer = storage.EventBuffer(received.extend, lambda _: None)
    try:
        assert storage.submit(blocked)
        assert entered.wait(2)
        for number in range(500):
            assert buffer.append({"event": "diagnostic.health", "event_seq": number}, 2)
        assert buffer.append({"event": "operation.end", "event_seq": 500}, 2)
        assert buffer.snapshot()["buffered_events"] == 2
        assert buffer.snapshot()["coalesced_by_type"]["diagnostic.health"] == 499
        assert buffer.snapshot()["dropped_by_type"] == {}
    finally:
        release.set()
    assert storage.flush(5)
    assert [item["event_seq"] for item in received] == [499, 500]


def test_shutdown_barrier_is_bounded_and_does_not_block_async_work(tmp_path):
    project = str(uuid4())
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        release.wait(10)

    async def scenario():
        assert storage.submit(blocked)
        assert entered.wait(2)
        with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())):
            diagnostic.record("run.result", status="paused")
        pending = asyncio.create_task(diagnostic.flush_diagnostics(0.05))
        await asyncio.sleep(0)
        assert not pending.done()
        assert not await pending
        release.set()
        assert await diagnostic.flush_diagnostics(5)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    result = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    assert result["status"] == "paused"
    assert result["events"][-1]["event"] == "run.end"


def test_oversized_safe_payload_cannot_consume_final_record_reserve(tmp_path):
    project = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())) as run:
        run._write("sdk.error", {"safe_fixture": "x" * storage.EventBuffer.MAX_BYTES})
    result = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    assert result["events"][-1]["event"] == "run.end"
    assert result["events"][-1]["queue"]["critical_dropped_by_type"]["sdk.error"] == 1


@pytest.mark.parametrize("partial", [False, True])
def test_failed_writer_batch_marks_details_incomplete_and_later_terminal_is_readable(
    tmp_path, monkeypatch, partial
):
    project = str(uuid4())
    original_open = Path.open

    class PartialWrite:
        def __init__(self, path):
            self.file = original_open(path, "ab")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.file.close()

        def write(self, data):
            self.file.write(data[:17])
            self.file.flush()
            raise OSError("simulated partial disk write")

    def fail(path, *args, **kwargs):
        if path.suffix == ".jsonl" and args and args[0] == "ab":
            if partial:
                return PartialWrite(path)
            raise PermissionError("simulated write failure")
        return original_open(path, *args, **kwargs)

    with diagnostic.diagnostic_run(tmp_path, project, str(uuid4())):
        assert storage.flush(5)
        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "open", fail)
            diagnostic.record_failure(
                RuntimeError("error sending request"), failure_origin="provider"
            )
            assert storage.flush(5)
        diagnostic.record("run.result", status="failed")
    report = diagnostic.export_diagnostics(tmp_path, project)
    result = report["runs"][0]
    assert "diagnostic_write_failed" in report["issues"]
    assert result["status"] == "failed"
    assert result["truncated"]
    assert not result["detail_integrity"]["complete"]
    final = result["events"][-1]
    assert final["event"] == "run.end"
    assert final["queue"]["write_unconfirmed_by_type"]["provider.failure"] == 1
    assert final["queue"]["critical_dropped_by_type"]["provider.failure"] == 1
    assert result["source_error_count"]["observed_value"] == 1
