"""Runtime maintenance evidence must remain read-only, bounded and private."""

import asyncio
import contextvars
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from app.adapters.outbound.copilot import copilot_adapter as adapter
from app.infrastructure.diagnostics import diagnostic_runtime as runtime


def test_environment_distinguishes_presence_from_unknown_usage_without_secrets():
    result = runtime.runtime_environment(
        {
            "HTTPS_PROXY": "http://PRIVATE_USER:PRIVATE_TOKEN@internal.PRIVATE:8080/SECRET",
            "NO_PROXY": "PRIVATE-hostname",
            "NODE_EXTRA_CA_CERTS": r"C:\PRIVATE\certificate.pem",
            "NODE_TLS_REJECT_UNAUTHORIZED": "0",
            "COPILOT_GITHUB_TOKEN": "PRIVATE_TOKEN",
        }
    )
    assert result["proxy_environment"]["HTTPS_PROXY"] == {
        "present": True,
        "protocol": "http",
        "authentication_present": True,
    }
    assert result["certificate_environment"]["NODE_EXTRA_CA_CERTS"] is True
    assert result["tls_verification_disabled_configured"] is True
    assert result["actual_proxy_usage"] == result["actual_certificate_usage"] == "unknown"
    assert "PRIVATE" not in json.dumps(result)
    assert "SECRET" not in json.dumps(result)


@pytest.mark.parametrize(
    ("value", "expected"), [("0", 5), ("999", 300), ("nan", 15), ("broken", 15), ("15", 15)]
)
def test_sampling_interval_is_bounded(value, expected):
    assert runtime.sampling_options({"MAE_DIAGNOSTICS_RESOURCE_INTERVAL_SECONDS": value}) == (
        True,
        expected,
    )
    assert runtime.sampling_options({"MAE_DIAGNOSTICS_RESOURCES": "0"}) == (False, 15)


def test_binary_identity_is_actual_off_thread_and_carries_context_without_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "runtime_capabilities", lambda: {"sdk_version": "1.0.13"})
    wrapper = tmp_path / "copilot-runtime.exe"
    wrapper.write_bytes(b"actual wrapper bytes")
    wrapper.with_name("runtime.node").write_bytes(b"actual library bytes")
    context = contextvars.ContextVar("runtime-test", default=None)
    context.set("expected")
    complete, results = threading.Event(), []

    def emit(name, payload):
        results.append((name, payload, context.get(), threading.get_ident()))
        complete.set()

    main_thread = threading.get_ident()
    runtime.capture_runtime_identity(wrapper, emit)
    assert complete.wait(5)
    name, payload, inherited, worker_thread = results[0]
    assert name == "runtime.identity"
    assert inherited == "expected" and worker_thread != main_thread
    files = payload["runtime"]["binaries"]
    assert [item["size_bytes"] for item in files] == [20, 20]
    assert all(len(item["sha256"]) == 64 for item in files)
    assert str(tmp_path) not in json.dumps(payload)


class FakeProcesses:
    def __init__(self, parent):
        self.parent = parent
        self.entries = {
            parent: {"ppid": 1, "name": "application.exe", "threads": 2},
            100: {"ppid": parent, "name": "copilot-runtime.exe", "threads": 3},
            101: {"ppid": 100, "name": "PRIVATE-child.exe", "threads": 4},
            200: {"ppid": 1, "name": "copilot-runtime.exe", "threads": 5},
            300: {"ppid": parent, "name": "PRIVATE-browser.exe", "threads": 6},
        }
        self.unreadable = set()
        self.codes = {}
        self.released = []
        self.closed = False

    def table(self):
        return self.entries.copy()

    def read(self, pid, entry):
        if pid in self.unreadable:
            raise PermissionError("PRIVATE")
        return {
            "pid": pid,
            "started_unix_seconds": float(pid),
            "cpu_seconds": 0.1,
            "rss_bytes": 1000,
            "threads": entry.get("threads"),
            "exit_code": self.codes.get(pid),
            "exit_code_visibility": "os_handle",
        }

    def release(self, pid):
        self.released.append(pid)

    def close(self):
        self.closed = True


def test_resources_only_include_application_and_runtime_descendants_and_observed_exits():
    events = []
    backend = FakeProcesses(os.getpid())
    monitor = runtime.RuntimeMonitor(
        lambda name, payload: events.append((name, payload)), backend=backend
    )
    monitor._capture("baseline")
    resources = events[-1][1]["resources"]
    assert {item["pid"] for item in resources["processes"]} == {os.getpid(), 100, 101}
    assert "PRIVATE" not in json.dumps(events)
    assert all(
        item["open_connections"] is None and "open_connections" in item["unavailable_metrics"]
        for item in resources["processes"]
    )
    del backend.entries[100]
    del backend.entries[101]
    backend.codes[100] = 17
    monitor._capture("post_cleanup")
    exits = [
        payload["process"]
        for name, payload in events
        if name == "runtime.process_no_longer_observed"
    ]
    assert len(exits) == 2
    assert next(item for item in exits if item["pid"] == 100)["exit_code"] == 17
    assert monitor.previous.keys() == {(os.getpid(), float(os.getpid()))}


def test_access_denied_does_not_invent_process_exit():
    events = []
    backend = FakeProcesses(os.getpid())
    monitor = runtime.RuntimeMonitor(
        lambda name, payload: events.append((name, payload)), backend=backend
    )
    monitor._capture("baseline")
    backend.unreadable.add(100)
    monitor._capture("periodic")
    assert not any(name == "runtime.process_no_longer_observed" for name, _ in events)
    assert any(
        item.get("status") == "unavailable" for item in events[-1][1]["resources"]["processes"]
    )


def test_known_exit_releases_handle_before_pid_can_be_reused():
    events = []
    backend = FakeProcesses(os.getpid())
    monitor = runtime.RuntimeMonitor(
        lambda name, payload: events.append((name, payload)), backend=backend
    )
    monitor._capture("baseline")
    backend.codes[100] = 9
    monitor._capture("periodic")
    assert 100 in backend.released
    assert any(
        name == "runtime.process_exit" and payload["process"]["exit_code"] == 9
        for name, payload in events
    )
    assert (100, 100.0) not in monitor.previous


def test_sampling_is_off_thread_and_close_is_bounded_even_if_os_query_blocks():
    entered, unblock = threading.Event(), threading.Event()
    backend = FakeProcesses(os.getpid())
    original_table = backend.table

    def table():
        entered.set()
        unblock.wait(5)
        return original_table()

    backend.table = table
    events = []
    monitor = runtime.RuntimeMonitor(
        lambda name, payload: events.append((name, payload)), backend=backend
    )
    try:
        monitor.start()
        assert entered.wait(2)
        started = time.monotonic()
        monitor.close()
        assert time.monotonic() - started < 0.5
    finally:
        unblock.set()
        monitor.thread.join(2)
    assert backend.closed
    final = [payload["resources"] for name, payload in events if name == "resource.sample"]
    assert final[-1]["reason"] == "post_cleanup"
    assert final[-1]["snapshot_cached"] is True


def test_disabled_sampler_starts_no_thread():
    events = []
    monitor = runtime.RuntimeMonitor(
        lambda name, payload: events.append((name, payload)), enabled=False
    )
    monitor.start()
    monitor.sample("baseline")
    monitor.close()
    assert monitor.thread is None
    assert len(events) == 1 and events[0][1]["resources"]["status"] == "disabled"


@pytest.mark.skipif(os.name != "nt", reason="Win32 resource reader")
def test_windows_resource_reader_queries_current_process_without_private_sdk():
    backend = runtime._WindowsProcesses()
    try:
        table = backend.table()
        sample = backend.read(os.getpid(), table[os.getpid()])
        assert sample["pid"] == os.getpid()
        assert sample["rss_bytes"] > 0 and sample["threads"] > 0
        assert sample["exit_code"] is None
        assert sample["started_unix_seconds"] > 0
    finally:
        backend.close()


def test_start_preserves_exact_child_env_and_does_not_retain_or_log_secrets(monkeypatch):
    events = []
    monkeypatch.setattr(
        adapter, "_runtime_event", lambda name, payload: events.append((name, payload))
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://PRIVATE_TOKEN@private.invalid:3128")
    connection = SimpleNamespace(env=None)

    class Client:
        async def start(self):
            assert connection.env == dict(os.environ)

    client = Client()
    adapter._runtime_clients[client] = {
        "connection": connection,
        "configured_environment": runtime.runtime_environment({}),
    }
    asyncio.run(adapter.start_client(client))
    assert connection.env is None
    env = next(
        payload["runtime_environment"] for name, payload in events if name == "runtime.environment"
    )
    assert env["configured"]["proxy_environment"]["HTTPS_PROXY"]["present"] is False
    assert env["passed_to_sdk"]["proxy_environment"]["HTTPS_PROXY"]["present"] is True
    assert env["actual_usage"] == "unknown"
    assert "PRIVATE_TOKEN" not in json.dumps(events) and "private.invalid" not in json.dumps(events)


def test_start_failure_propagates_unchanged_and_restores_connection_env(monkeypatch):
    monkeypatch.setattr(adapter, "_runtime_event", lambda *_: None)
    connection = SimpleNamespace(env={"HTTP_PROXY": "PRIVATE"})
    original = connection.env
    failure = RuntimeError("SDK startup error")

    class Client:
        async def start(self):
            raise failure

    client = Client()
    adapter._runtime_clients[client] = {"connection": connection, "configured_environment": {}}
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(adapter.start_client(client))
    assert caught.value is failure and connection.env is original


def test_cleanup_keeps_existing_force_stop_fallback_and_records_boundary(monkeypatch):
    events = []
    monkeypatch.setattr(
        adapter, "_runtime_event", lambda name, payload: events.append((name, payload))
    )

    class Client:
        forced = False

        async def stop(self):
            raise TimeoutError("PRIVATE transport")

        async def force_stop(self):
            self.forced = True

    client = Client()
    asyncio.run(adapter.stop_client(client))
    assert client.forced
    assert [payload["runtime"]["phase"] for _, payload in events] == ["pre_cleanup", "post_cleanup"]
    assert "PRIVATE" not in json.dumps(events)


def test_sdk_returned_stop_errors_are_submitted_to_sanitizer(monkeypatch):
    failures = []
    monkeypatch.setattr(
        adapter.diagnostics,
        "record_failure",
        lambda error, **metadata: failures.append((error, metadata)),
    )
    failure = RuntimeError("PRIVATE cleanup error")

    class Client:
        async def stop(self):
            return [failure]

    asyncio.run(adapter.stop_client(Client()))
    assert failures == [(failure, {"failure_origin": "cleanup"})]


def test_local_status_observer_never_retains_unexpected_version_text(monkeypatch):
    events = []
    monkeypatch.setattr(
        adapter, "_runtime_event", lambda name, payload: events.append((name, payload))
    )

    class Client:
        async def get_status(self):
            return SimpleNamespace(version="PRIVATE server details", protocol_version=999999)

    asyncio.run(adapter._observe_runtime_status(Client()))
    assert events[0][1]["runtime"]["observed_version"] == "unknown"
    assert events[0][1]["runtime"]["protocol_version"] is None
    assert "PRIVATE" not in json.dumps(events)


def test_local_status_observer_reads_public_sdk_response_fields(monkeypatch):
    from copilot.client import GetStatusResponse

    events = []
    monkeypatch.setattr(
        adapter, "_runtime_event", lambda name, payload: events.append((name, payload))
    )

    class Client:
        async def get_status(self):
            return GetStatusResponse(version="1.0.83", protocol_version=2)

    asyncio.run(adapter._observe_runtime_status(Client()))
    assert events == [
        (
            "runtime.status",
            {
                "runtime": {
                    "observed_version": "1.0.83",
                    "protocol_version": 2,
                    "source": "public_status_rpc",
                }
            },
        )
    ]
