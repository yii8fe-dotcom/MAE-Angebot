"""Offline support probe checks: native call path, bounded cleanup and no payload export."""

import asyncio
import hashlib
import json
import os
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.adapters.inbound.desktop import desktop, desktop_runtime
from app.adapters.outbound.copilot import copilot_adapter as adapter
from app.infrastructure.diagnostics import diagnostic_runtime as runtime
from app.infrastructure.diagnostics import diagnostic_storage as storage
from app.support import provider_probe as probe


class FakeClient:
    def __init__(self, *, failure_at=None, response=None, hang=False):
        self.failure_at = failure_at
        self.response = json.dumps(probe.EXPECTED) if response is None else response
        self.hang = hang
        self.sessions = []
        self.configs = []
        self.sent = []
        self.active = self.high_watermark = self.stopped = 0

    async def get_auth_status(self):
        # The runtime's login status can read "unauthenticated" for a working token.
        raise AssertionError("auth.getStatus must not gate the provider probe")

    async def create_session(self, **config):
        number = len(self.sessions)
        self.configs.append(config)
        owner = self

        class Session:
            aborted = disconnected = False

            async def send_and_wait(self, prompt, *, timeout):
                owner.sent.append((prompt, timeout))
                owner.active += 1
                owner.high_watermark = max(owner.high_watermark, owner.active)
                try:
                    config["on_event"](SimpleNamespace(type="session.idle", data=SimpleNamespace()))
                    if owner.hang:
                        await asyncio.Future()
                    await asyncio.sleep(0.01)
                    if number == owner.failure_at:
                        raise ConnectionResetError("ECONNRESET credential=NEVER_EXPORT_SECRET")
                    return SimpleNamespace(data=SimpleNamespace(content=owner.response))
                finally:
                    owner.active -= 1

            async def abort(self):
                self.aborted = True

            async def disconnect(self):
                self.disconnected = True

        session = Session()
        self.sessions.append(session)
        return session

    async def stop(self):
        self.stopped += 1


@pytest.fixture(autouse=True)
def diagnostic_resources(monkeypatch):
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
    assert storage.flush(10)
    yield
    assert storage.flush(10)


def install_fake(monkeypatch, client):
    async def start(_client):
        pass

    async def stop(_client):
        await _client.stop()

    async def models(_client):
        return {"gpt-5.6-luna": object()}

    monkeypatch.setattr(adapter, "new_client", lambda: client)
    monkeypatch.setattr(adapter, "start_client", start)
    monkeypatch.setattr(adapter, "stop_client", stop)
    monkeypatch.setattr(probe, "available_models", models)
    monkeypatch.setattr(probe, "validate_options", lambda *_: None)


def options(count=1, concurrency=1):
    return probe.ProbeOptions("gpt-5.6-luna", "max", "default", count, concurrency)


def execute(tmp_path, selected):
    with probe._trace_environment(selected.execution_seconds + probe.CLEANUP_SECONDS):
        return asyncio.run(probe._execute(selected, tmp_path, str(uuid4())))


def events(report):
    return report["runs"][0]["events"]


def test_four_native_calls_keep_settings_validate_and_export_no_payload(tmp_path, monkeypatch):
    client = FakeClient()
    install_fake(monkeypatch, client)
    report = execute(tmp_path, options(4, 4))
    assert report["probe"]["status"] == "completed"
    assert len(client.sent) == client.high_watermark == 4
    assert all(prompt == probe.PROMPT and timeout == 600 for prompt, timeout in client.sent)
    assert all(config["model"] == "gpt-5.6-luna" for config in client.configs)
    assert all(
        config["reasoning_effort"] == "max" and config["context_tier"] == "default"
        for config in client.configs
    )
    assert all(
        not config["enable_session_store"] and not config["enable_config_discovery"]
        for config in client.configs
    )
    assert all(session.disconnected and not session.aborted for session in client.sessions)
    assert client.stopped == 1
    assert len([event for event in events(report) if event["event"] == "job.completed"]) == 4
    assert (
        len(
            [
                event
                for event in events(report)
                if event["event"] == "operation.start" and event["operation"] == "send_and_wait"
            ]
        )
        == 4
    )
    encoded = json.dumps(report)
    assert probe.PROMPT not in encoded and client.response not in encoded
    assert report["probe"]["project_documents_read"] is False
    assert report["runs"][0]["status"] == "completed"


def test_provider_failure_drains_all_other_calls_and_preserves_evidence(tmp_path, monkeypatch):
    client = FakeClient(failure_at=0)
    install_fake(monkeypatch, client)
    report = execute(tmp_path, options(4, 4))
    assert len(client.sent) == 4
    assert [call["status"] for call in report["probe"]["calls"]].count("completed") == 3
    assert report["probe"]["status"] == "failed"
    assert client.sessions[0].aborted
    assert all(session.disconnected for session in client.sessions)
    assert "NEVER_EXPORT_SECRET" not in json.dumps(report)
    assert any(
        "connection_reset" in event.get("error", {}).get("categories", [])
        for event in events(report)
    )
    assert not any(event["event"] == "pool.item_cancelled" for event in events(report))
    assert report["runs"][0]["status"] == "failed"


@pytest.mark.parametrize(
    "response",
    [
        "PRIVATE_MODEL_RESPONSE",
        '{"complete":1,"probe":"mae-provider-probe-v1","sum":6}',
        '{"complete":true,"probe":"mae-provider-probe-v1","sum":6.0}',
    ],
)
def test_invalid_response_is_not_exported_or_retried(tmp_path, monkeypatch, response):
    client = FakeClient(response=response)
    install_fake(monkeypatch, client)
    report = execute(tmp_path, options())
    assert report["probe"]["calls"][0]["issue"] == "unexpected_response_shape"
    assert len(client.sent) == 1
    assert "PRIVATE_MODEL_RESPONSE" not in json.dumps(report)


def test_execution_watchdog_marks_timeout_and_cleans_sessions(tmp_path, monkeypatch):
    client = FakeClient(hang=True)
    install_fake(monkeypatch, client)
    monkeypatch.setattr(probe.ProbeOptions, "execution_seconds", property(lambda _: 0.04))
    report = execute(tmp_path, options(4, 4))
    assert report["probe"]["issue"] == "probe_execution_deadline"
    assert len(client.sent) == 4
    assert all(session.aborted and session.disconnected for session in client.sessions)
    cancelled = [event for event in events(report) if event["event"] == "pool.item_cancelled"]
    assert len(cancelled) == 4
    assert all(event["cancellation"]["source"] == "timeout" for event in cancelled)
    assert client.stopped == 1


def test_startup_watchdog_cleans_client_and_exports_without_model_call(tmp_path, monkeypatch):
    client = FakeClient()
    install_fake(monkeypatch, client)

    async def blocked_start(_client):
        await asyncio.Future()

    monkeypatch.setattr(adapter, "start_client", blocked_start)
    monkeypatch.setattr(probe, "STARTUP_SECONDS", 0.03)
    report = execute(tmp_path, options())
    assert report["probe"]["issue"] == "probe_startup_deadline"
    assert report["runs"][0]["status"] == "failed"
    assert client.sent == [] and client.stopped == 1
    assert any(
        event["event"] == "cancellation.requested" and event["cancellation"]["source"] == "timeout"
        for event in events(report)
    )


def test_cleanup_escalation_bounds_adapter_that_catches_first_cancellation(tmp_path, monkeypatch):
    client = FakeClient()
    install_fake(monkeypatch, client)
    first_cancel = []

    async def blocked_cleanup(_client):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            first_cancel.append(True)
            await asyncio.Future()

    monkeypatch.setattr(adapter, "stop_client", blocked_cleanup)
    monkeypatch.setattr(probe, "CLEANUP_SECONDS", 0.03)
    report = execute(tmp_path, options())
    assert first_cancel == [True]
    assert report["probe"]["issue"] == "probe_cleanup_incomplete"
    assert report["runs"][0]["status"] == "failed"
    assert any(event["event"] == "cleanup.error" for event in events(report))


def test_external_cancellation_still_exports_and_cleans(tmp_path, monkeypatch):
    client = FakeClient(hang=True)
    install_fake(monkeypatch, client)

    async def cancel():
        task = asyncio.create_task(probe._execute(options(), tmp_path, str(uuid4())))
        while not client.sent:
            await asyncio.sleep(0)
        task.cancel()
        return await task

    report = asyncio.run(cancel())
    assert report["probe"]["status"] == "cancelled"
    assert report["runs"][0]["status"] == "cancelled"
    assert client.stopped == 1 and client.sessions[0].disconnected


def test_profile_lock_refuses_probe_before_credentials_or_network(tmp_path, monkeypatch):

    class Locked:
        def __init__(self, profile):
            assert profile == tmp_path

        def acquire(self):
            return False

    monkeypatch.setattr(desktop_runtime, "InstanceLock", Locked)
    monkeypatch.setattr(
        desktop_runtime, "prepare", lambda _: pytest.fail("must not load credentials")
    )
    output = tmp_path / "probe.json"
    assert probe.run_probe(tmp_path, output, options()) == 2
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["probe"]["issue"] == "desktop_profile_already_in_use"
    assert report["runs"] == []


def test_probe_uses_local_profile_restores_trace_and_exports_only_safe_data(tmp_path, monkeypatch):

    client = FakeClient()
    install_fake(monkeypatch, client)
    profile = tmp_path / "local-profile"
    closed = []
    loaded = []

    class Lock:
        def __init__(self, path):
            assert path == profile

        def acquire(self):
            return True

        def close(self):
            closed.append(True)

    def prepare(path):
        loaded.append(path)
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "LOCAL_DPAPI_LOGIN_NEVER_EXPORT")

    monkeypatch.setattr(desktop_runtime, "InstanceLock", Lock)
    monkeypatch.setattr(desktop_runtime, "prepare", prepare)
    monkeypatch.setenv("MAE_DIAGNOSTICS_SDK_TRACE", "0")
    monkeypatch.setenv("MAE_DIAGNOSTICS_SDK_TRACE_EVENTS", "111")
    output = tmp_path / "result.json"
    assert probe.run_probe(profile, output, options()) == 0
    assert loaded == [profile] and closed == [True]
    assert os.environ["MAE_DIAGNOSTICS_SDK_TRACE"] == "0"
    assert os.environ["MAE_DIAGNOSTICS_SDK_TRACE_EVENTS"] == "111"
    assert "LOCAL_DPAPI_LOGIN_NEVER_EXPORT" not in output.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp"))


def test_cli_requires_explicit_options_and_routes_packaged_entry(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(probe, "run_probe", lambda *args: calls.append(args) or 0)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "MAE-Agent.exe",
            "--provider-probe",
            "--profile-dir",
            str(tmp_path),
            "--probe-model",
            "gpt-5.6-luna",
            "--probe-effort",
            "max",
            "--probe-context",
            "default",
            "--probe-count",
            "4",
            "--probe-concurrency",
            "4",
            "--result",
            str(tmp_path / "probe.json"),
        ],
    )
    assert desktop.main() == 0
    assert calls[0] == (tmp_path, tmp_path / "probe.json", options(4, 4))
    monkeypatch.setattr(sys, "argv", ["MAE-Agent.exe", "--provider-probe"])
    with pytest.raises(SystemExit) as error:
        desktop.main()
    assert error.value.code == 2


def test_build_identity_hashes_only_code_and_lock_not_documents_or_profile(tmp_path, monkeypatch):
    # The module's place inside the checkout, at whatever depth it currently sits.
    source = tmp_path.joinpath(*runtime.__name__.split(".")).with_suffix(".py")
    source.parent.mkdir(parents=True)
    source.write_text("first", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("locked-version", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("metadata", encoding="utf-8")
    secret = tmp_path / "runtime.env"
    secret.write_text("SECRET_AND_PRIVATE_PATH", encoding="utf-8")
    monkeypatch.setattr(runtime, "__file__", str(source))
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    identity = runtime.application_build_identity()
    secret.write_text("changed secret", encoding="utf-8")
    assert runtime.application_build_identity() == identity
    source.write_text("second changed version", encoding="utf-8")
    changed = runtime.application_build_identity()
    assert changed["sha256"] != identity["sha256"]
    assert changed["file_count"] == 3
    assert str(tmp_path) not in json.dumps(changed)


def test_frozen_build_identity_matches_actual_executable_sha256(tmp_path, monkeypatch):
    executable = tmp_path / "MAE-Agent.exe"
    executable.write_bytes(b"not executed fake binary")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    identity = runtime.application_build_identity()
    assert identity["basis"] == "running_executable_sha256"
    assert identity["sha256"] == hashlib.sha256(executable.read_bytes()).hexdigest()
    assert str(tmp_path) not in json.dumps(identity)
