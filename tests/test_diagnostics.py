"""Permanent diagnostics must explain timing without retaining sensitive payloads."""

import asyncio
import json
import socket
import ssl
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.infrastructure.diagnostics import diagnostics as diagnostic


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (TimeoutError("waiting for session.idle"), "timeout"),
        (RuntimeError("HTTP 407 Proxy Authentication Required"), "proxy_auth"),
        (RuntimeError("HTTP 401 unauthorized"), "auth"),
        (RuntimeError("HTTP 403 forbidden"), "auth"),
        (RuntimeError("HTTP 429"), "rate_limit"),
        (RuntimeError("getaddrinfo ENOTFOUND"), "dns"),
        (RuntimeError("CERT_HAS_EXPIRED"), "tls"),
        (RuntimeError("ECONNRESET"), "connection_reset"),
        (RuntimeError("HTTP 502"), "upstream_502"),
        (RuntimeError("HTTP 503"), "upstream_503"),
        (RuntimeError("HTTP 504"), "upstream_504"),
        (RuntimeError("runtime process exited"), "runtime_exit"),
        (asyncio.CancelledError(), "cancelled"),
    ],
)
def test_error_categories(error, category):
    assert category in diagnostic.error_evidence(error)["categories"]


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (ConnectionResetError(), "connection_reset"),
        (BrokenPipeError("Verbindung unterbrochen"), "connection_reset"),
        (ConnectionRefusedError(), "connection_refused"),
        (socket.gaierror(), "dns"),
        (ssl.SSLError(), "tls"),
        (RuntimeError("os error 10054"), "connection_reset"),
        (RuntimeError("[WinError 10060] unbekannt"), "timeout"),
        (RuntimeError("os error 10061"), "connection_refused"),
        (RuntimeError("os error 11001"), "dns"),
    ],
)
def test_localized_or_empty_transport_errors(error, category):
    assert category in diagnostic.error_evidence(error)["categories"]


def test_application_deadline_is_distinct_from_generic_network_timeout():
    deadline = diagnostic.error_evidence(
        TimeoutError("Timeout after 150.0s waiting for session.idle")
    )
    transport = diagnostic.error_evidence(TimeoutError("socket timed out"))
    assert "application_timeout" in deadline["categories"]
    assert "application_timeout" not in transport["categories"]
    assert "timeout" in transport["categories"]


def test_request_ids_and_public_host_are_extracted_without_internal_urls():
    identifier = "req_" + uuid4().hex
    error = RuntimeError(
        "request_id: " + identifier + " HTTP 502 from "
        "https://api.individual.githubcopilot.com/path?key=PRIVATE "
        "https://private.internal.corp/customer"
    )
    evidence = diagnostic.error_evidence(error)
    assert evidence["request_id"] == identifier
    assert evidence["service_host"] == "api.individual.githubcopilot.com"
    assert "PRIVATE" not in json.dumps(evidence)
    assert "private.internal" not in json.dumps(evidence)
    assert "request_id" not in diagnostic.error_evidence(RuntimeError("request_id: SECRET-TOKEN"))


def test_unusual_exception_properties_cannot_break_diagnostics():
    class BadError(Exception):
        @property
        def status_code(self):
            raise ValueError("broken SDK property")

    assert diagnostic.error_evidence(BadError())["extraction_incomplete"]


def test_validation_payload_and_arbitrary_error_codes_are_not_transport_evidence():
    class ValidationError(ValueError):
        pass

    error = ValidationError("input_value='HTTP 407 CERT_SECRET_CUSTOMER ERR_SECRET_API_KEY'")
    evidence = diagnostic.error_evidence(error)
    assert evidence["categories"] == ["validation"]
    assert evidence["codes"] == []
    transport = diagnostic.error_evidence(RuntimeError("CERT_SECRET_CUSTOMER ERR_SECRET_API_KEY"))
    assert transport["codes"] == []
    assert "SECRET" not in json.dumps(transport)


def test_windows_proxy_snapshot_exports_only_booleans(monkeypatch):
    import sys
    from contextlib import nullcontext

    monkeypatch.setattr(diagnostic.platform, "system", lambda: "Windows")
    registry = SimpleNamespace(
        HKEY_CURRENT_USER=1,
        OpenKey=lambda *_args: nullcontext("ignored"),
        QueryValueEx=lambda _key, name: (
            {"ProxyEnable": 1, "AutoConfigURL": "http://user:secret@internal/pac", "AutoDetect": 1}[
                name
            ],
            1,
        ),
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)
    snapshot = diagnostic._windows_proxy_snapshot()
    assert snapshot == {
        "status": "available",
        "manual_proxy_enabled": True,
        "pac_configured": True,
        "automatic_detection_enabled": True,
    }
    assert "internal" not in json.dumps(snapshot)


def test_missing_windows_proxy_values_are_unknown(monkeypatch):
    import sys
    from contextlib import nullcontext

    def missing_value(_key, _name):
        raise FileNotFoundError()

    monkeypatch.setattr(diagnostic.platform, "system", lambda: "Windows")
    monkeypatch.setitem(
        sys.modules,
        "winreg",
        SimpleNamespace(
            HKEY_CURRENT_USER=1,
            OpenKey=lambda *_args: nullcontext("ignored"),
            QueryValueEx=missing_value,
        ),
    )
    assert diagnostic._windows_proxy_snapshot() == {
        "status": "available",
        "manual_proxy_enabled": None,
        "pac_configured": None,
        "automatic_detection_enabled": None,
    }


def test_run_initialization_failure_is_nonfatal(tmp_path, monkeypatch):
    def broken_run(*_args, **_kwargs):
        raise OSError("cannot initialize diagnostics")

    monkeypatch.setattr(diagnostic, "RunDiagnostics", broken_run)
    with diagnostic.diagnostic_run(tmp_path, str(uuid4()), "safe") as run:
        run.event("ignored")
        with diagnostic.operation("work"):
            pass
    assert diagnostic._current_run.get() is None


def test_operation_initialization_failure_does_not_interrupt_work(tmp_path, monkeypatch):
    project = str(uuid4())

    def broken_metadata(_values):
        raise ValueError("internal diagnostic failure")

    with diagnostic.diagnostic_run(tmp_path, project, "safe"):
        monkeypatch.setattr(diagnostic, "_metadata", broken_metadata)
        with diagnostic.operation("vision.call") as op:
            op.event("anything")
            op.on_sdk_event(SimpleNamespace(type="session.idle"))
    assert (
        "diagnostic_operation_failed" in diagnostic.export_diagnostics(tmp_path, project)["issues"]
    )


def test_sdk_activity_checkpoints_are_rate_limited_and_survive_missing_terminal(
    tmp_path, monkeypatch
):
    project = str(uuid4())
    clock = [100.0]
    monkeypatch.setattr(diagnostic.time, "monotonic", lambda: clock[0])
    with (
        diagnostic.diagnostic_run(tmp_path, project, "checkpoints"),
        diagnostic.operation("send_and_wait") as op,
    ):
        for number in range(90):
            clock[0] = 100.0 + number
            op.on_sdk_event(SimpleNamespace(type="assistant.message_delta"))
    run = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    checkpoints = [event for event in run["events"] if event["event"] == "sdk.activity"]
    assert len(checkpoints) == 3
    assert [e["sdk"]["event_counts"]["assistant.message_delta"] for e in checkpoints] == [1, 31, 61]


def test_original_error_chain_preserved_without_messages_or_source(tmp_path):
    secret = "SecretDocumentContentsBearerToken123"
    try:
        try:
            raise TimeoutError(secret)
        except TimeoutError as cause:
            raise RuntimeError("https://user:password@internal.corp/" + secret) from cause
    except RuntimeError as error:
        evidence = diagnostic.error_evidence(error)
    serialized = json.dumps(evidence)
    assert evidence["types"] == ["RuntimeError", "TimeoutError"]
    assert evidence["categories"] == ["timeout"]
    assert evidence["stack"]
    for sensitive in (secret, "password", "internal.corp", str(tmp_path)):
        assert sensitive not in serialized
    assert all(set(frame) == {"file", "line", "function"} for frame in evidence["stack"])


def test_private_inputs_ignored_and_sdk_stream_is_aggregated(tmp_path, monkeypatch):
    project = str(uuid4())
    secret = "SECRET-PROMPT-API-KEY"
    monkeypatch.setenv("HTTPS_PROXY", "https://user:password@internal.example:443/private")
    monkeypatch.setenv("SSL_CERT_FILE", "C:/Users/SecretPerson/corporate.pem")
    with diagnostic.diagnostic_run(tmp_path, project, "run-1", prompt=secret):
        with diagnostic.operation(
            "vision.call", page_number=1, image_bytes=123, document_name=secret, prompt=secret
        ) as op:
            for _ in range(1000):
                op.on_sdk_event(
                    SimpleNamespace(
                        type="assistant.message_delta", data=SimpleNamespace(content=secret)
                    )
                )
            op.on_sdk_event(SimpleNamespace(type="session." + secret))
            op.on_sdk_event(
                SimpleNamespace(
                    type="session.error",
                    data=SimpleNamespace(message="HTTP 407 " + secret, error_type="provider_error"),
                )
            )
            diagnostic.record("request.metadata", authorization=secret, response_body=secret)
        diagnostic.record("run.result", status="failed")
    exported = diagnostic.export_diagnostics(tmp_path, project)
    run = exported["runs"][0]
    assert run["status"] == "failed"
    assert "proxy_auth" in run["error_categories"]
    # Milestones and two bounded resource samples are independent of the 1,000 deltas.
    assert len(run["events"]) < 20
    end = next(e for e in run["events"] if e["event"] == "operation.end")
    assert end["sdk"]["event_counts"]["assistant.message_delta"] == 1000
    assert end["sdk"]["event_counts"]["other"] == 1
    assert end["sdk"]["first_event_seconds"] <= end["sdk"]["last_event_seconds"]
    assert run["events"][0]["network"]["proxy_usage"] == "not_verified"
    assert run["events"][0]["network"]["proxy_environment"]["HTTPS_PROXY"] == {
        "present": True,
        "protocol": "https",
        "authentication_present": True,
    }
    serialized = json.dumps(exported)
    for sensitive in (secret, "password", "internal.example", "SecretPerson", "corporate.pem"):
        assert sensitive not in serialized


def test_nested_concurrent_runs_and_cancellation_are_isolated(tmp_path):
    projects = [str(uuid4()), str(uuid4())]

    async def run_one(project, cancel):
        with diagnostic.diagnostic_run(tmp_path, project, project), diagnostic.operation("outer"):
            await asyncio.sleep(0)
            with diagnostic.operation("inner"):
                diagnostic.record("checkpoint", document_id=project)
                await asyncio.sleep(0)
                if cancel:
                    raise asyncio.CancelledError()

    async def main():
        return await asyncio.gather(
            run_one(projects[0], True), run_one(projects[1], False), return_exceptions=True
        )

    answers = asyncio.run(main())
    assert isinstance(answers[0], asyncio.CancelledError)
    for project, status in zip(projects, ("cancelled", "completed"), strict=True):
        run = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
        assert run["status"] == status
        assert {e["run_id"] for e in run["events"]} == {project}
        assert not run["unfinished_operations"]
        starts = [e for e in run["events"] if e["event"] == "operation.start"]
        assert starts[1]["parent_operation_id"] == starts[0]["operation_id"]
    assert diagnostic._current_run.get() is None
    with diagnostic.operation("outside") as op:
        assert op.run is None


def test_unique_executions_retention_and_export_without_live_context(tmp_path):
    project = str(uuid4())
    for _ in range(diagnostic.MAX_RUNS + 3):
        with diagnostic.diagnostic_run(tmp_path, project, "same-run"):
            diagnostic.record("checkpoint", page_number=3)
    export = diagnostic.export_diagnostics(tmp_path, project)
    files = list((tmp_path / "diagnostics" / project).glob("*.jsonl"))
    assert len(files) == diagnostic.MAX_RUNS
    assert len({r["execution_id"] for r in export["runs"]}) == diagnostic.MAX_RUNS
    assert all(r["run_id"] == "same-run" for r in export["runs"])
    # Simulate restart: persisted records alone suffice; no live Python objects needed.
    diagnostic._issues.clear()
    assert diagnostic.export_diagnostics(tmp_path, project)["runs"] == export["runs"]


def test_truncation_keeps_operation_and_run_terminal_summaries(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostic, "MAX_RUN_BYTES", 16000)
    project = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project, "bounded"):
        with diagnostic.operation("send_and_wait"):
            for number in range(200):
                diagnostic.record("checkpoint", count=number)
        diagnostic.record("run.result", status="failed")
    run = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    assert run["status"] == "failed"
    assert run["truncated"] and run["dropped_events"] > 0
    assert run["events"][-1]["event"] == "run.end"
    assert any(e["event"] == "operation.end" for e in run["events"])
    assert not run["unfinished_operations"]
    assert next((tmp_path / "diagnostics" / project).glob("*.jsonl")).stat().st_size <= 16000


def test_missing_terminal_record_is_reported_as_unfinished(tmp_path):
    project = str(uuid4())
    with (
        diagnostic.diagnostic_run(tmp_path, project, "interrupted"),
        diagnostic.operation("send_and_wait"),
    ):
        pass
    path = next((tmp_path / "diagnostics" / project).glob("*.jsonl"))
    records = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text(
        "\n".join(json.dumps(e) for e in records if e["event"] not in ("run.end", "operation.end"))
        + "\n"
    )
    run = diagnostic.export_diagnostics(tmp_path, project)["runs"][0]
    assert run["status"] == "unfinished"
    assert run["unfinished_operations"][0]["operation"] == "send_and_wait"


def test_write_failure_cannot_change_analysis_outcome(tmp_path, monkeypatch):
    project = str(uuid4())
    original = Path.open

    def broken_open(path, *args, **kwargs):
        if path.suffix == ".jsonl":
            raise PermissionError("internal forbidden path")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", broken_open)
    with (
        diagnostic.diagnostic_run(tmp_path, project, "cannot-write"),
        diagnostic.operation("vision.call"),
    ):
        diagnostic.record("checkpoint", count=1)
    assert "diagnostic_write_failed" in diagnostic.export_diagnostics(tmp_path, project)["issues"]
    with (
        pytest.raises(TimeoutError),
        diagnostic.diagnostic_run(tmp_path, project, "cannot-write-error"),
        diagnostic.operation("vision.call"),
    ):
        raise TimeoutError("original error is preserved")


def test_invalid_project_identifier_cannot_escape_diagnostics_directory(tmp_path):
    with diagnostic.diagnostic_run(tmp_path, "../../escape", "run"):
        pass
    assert not (tmp_path / "diagnostics").exists()
    assert diagnostic.export_diagnostics(tmp_path, "../../escape")["issues"]
