"""Read-only runtime evidence; never inspect payloads, command lines or credentials.

The SDK exposes no public process handle. Processes are therefore observed through
the OS, scoped to this application and its native Copilot descendants. They cannot
be assigned conclusively to an individual SDK client when clients overlap.
"""

# Diagnostic failures must not affect document processing or disclose exception text.
# ruff: noqa: BLE001, S110

import contextvars
import ctypes
import hashlib
import math
import os
import platform
import re
import sys
import threading
import time
from collections import deque
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.]{1,32})?\Z")
_RUNTIME_NAMES = {"copilot-runtime", "copilot-runtime.exe"}
_IDENTITIES = {}
_APPLICATION_IDENTITIES = {}
_IDENTITY_LOCK = threading.Lock()
_METRICS = ("rss_bytes", "private_bytes", "cpu_seconds", "threads", "handles", "open_connections")


def safe_version(value):
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else "unknown"


def application_build_identity():
    """Hash only application code, never profiles, environments or document data.

    Collection happens at run initialization before provider processing. Cache
    keys include file size/mtime, and mutations during hashing invalidate evidence.
    Paths are internal cache keys and are never included in the returned record.
    """
    frozen = bool(getattr(sys, "frozen", False))
    result = {
        "execution_mode": "frozen" if frozen else "source",
        "basis": "running_executable_sha256"
        if frozen
        else "app_python_pyproject_and_uv_lock_sha256",
    }
    try:
        if frozen:
            files = [("executable", Path(sys.executable))]
        else:
            # The checkout root lies one level above the app package.
            root = Path(__file__).resolve().parents[__name__.count(".")]
            files = []
            for file in (root / "app").rglob("*.py"):
                if file.is_file():
                    files.append((file.relative_to(root).as_posix(), file))
                if len(files) > 512:
                    return {**result, "status": "file_limit_or_missing_code"}
            files.sort()
            files += [
                (name, root / name)
                for name in ("pyproject.toml", "uv.lock")
                if (root / name).is_file()
            ]
        if not files or len(files) > 512:
            return {**result, "status": "file_limit_or_missing_code"}
        signature = tuple(
            (str(path), path.stat().st_size, path.stat().st_mtime_ns) for _, path in files
        )
        byte_limit = (512 if frozen else 16) * 1024 * 1024
        if sum(size for _, size, _ in signature) > byte_limit:
            return {**result, "status": "byte_limit"}
        with _IDENTITY_LOCK:
            cached = _APPLICATION_IDENTITIES.get(signature)
        if cached is not None:
            return dict(cached)
        digest = hashlib.sha256()
        read_bytes = 0
        for name, path in files:
            if not frozen:
                digest.update(name.encode("utf-8") + b"\0")
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(64 * 1024), b""):
                    read_bytes += len(chunk)
                    if read_bytes > byte_limit:
                        return {**result, "status": "byte_limit"}
                    digest.update(chunk)
            if not frozen:
                digest.update(b"\0")
        after = tuple(
            (str(path), path.stat().st_size, path.stat().st_mtime_ns) for _, path in files
        )
        if signature != after:
            return {**result, "status": "changed_during_capture"}
        captured = {
            **result,
            "status": "captured",
            "sha256": digest.hexdigest(),
            "file_count": len(files),
            "size_bytes": sum(size for _, size, _ in signature),
        }
        with _IDENTITY_LOCK:
            if len(_APPLICATION_IDENTITIES) >= 8:
                _APPLICATION_IDENTITIES.clear()
            _APPLICATION_IDENTITIES[signature] = captured
        return dict(captured)
    except Exception:
        return {**result, "status": "unavailable"}


def runtime_environment(environ=None):
    """Configuration evidence, explicitly not evidence of the route actually used."""
    env = os.environ if environ is None else environ
    proxies = {}
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        value = env.get(name, "")
        item = {"present": bool(value)}
        if value:
            try:
                parsed = urlsplit(value if "://" in value else "http://" + value)
                item.update(
                    protocol=parsed.scheme
                    if parsed.scheme in {"http", "https", "socks4", "socks5", "socks5h"}
                    else "other",
                    authentication_present=parsed.username is not None,
                )
            except (TypeError, ValueError):
                item["parseable"] = False
        proxies[name] = item
    return {
        "proxy_environment": proxies,
        "no_proxy_present": bool(env.get("NO_PROXY") or env.get("no_proxy")),
        "disable_websocket_responses_configured": bool(
            env.get("COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES")
        ),
        "disable_websocket_http_fallback_configured": bool(
            env.get("COPILOT_CLI_DISABLE_WEBSOCKET_HTTP_FALLBACK")
        ),
        "certificate_environment": {
            name: bool(env.get(name))
            for name in (
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "REQUESTS_CA_BUNDLE",
                "CURL_CA_BUNDLE",
                "NODE_EXTRA_CA_CERTS",
            )
        },
        "tls_verification_disabled_configured": env.get("NODE_TLS_REJECT_UNAUTHORIZED") == "0",
        "actual_proxy_usage": "unknown",
        "actual_certificate_usage": "unknown",
    }


def runtime_capabilities():
    """The visibility contract verified against the installed 1.0.13 SDK source."""
    try:
        sdk = safe_version(version("github-copilot-sdk"))
    except Exception:
        sdk = "unknown"
    try:
        from copilot._cli_version import CLI_VERSION

        pinned = safe_version(CLI_VERSION)
    except Exception:
        pinned = "unknown"
    from app.infrastructure.diagnostics.diagnostic_transport import MODEL_EVENTS, trace_options

    return {
        "sdk_version": sdk,
        "pinned_runtime_version": pinned,
        "transport": "stdio",
        "runtime_log_level": "none",
        "raw_debug_logging_enabled_by_app": False,
        "process_identity_source": "os_parent_and_executable",
        "process_client_assignment": "unknown",
        "sdk_process_api": "not_exposed",
        "sdk_http_timeout": "not_exposed",
        "sdk_transport_retry_policy": "not_exposed",
        "sdk_model_event_schema": {
            "events": list(MODEL_EVENTS),
            "support": "verified_installed_schema"
            if sdk == "1.0.13"
            else "not_verified_for_version",
            "runtime_emission": "must_be_observed_in_run",
            "failure_fields": [
                "error_type",
                "error_message",
                "error_code",
                "failure_kind",
                "transport",
                "duration",
                "status_code",
                "provider_call_id",
                "api_call_id",
                "service_request_id",
            ],
            "scope": "logical_dispatch_not_http_attempt_count",
        },
        "safe_sdk_trace": trace_options(),
        "sdk_session_error_bridge": "message_only_exception_other_fields_not_transferred",
        "typed_event_unknown_wire_fields": "discarded_before_application_callback",
        "native_http_attempt_observation": "not_exposed_by_passive_public_interface",
        "model_request_handler": "mae_httpx_and_websockets",
        "model_proxy_resolution": "environment_with_no_proxy_bypass",
        "model_transport_evaluates_pac": False,
        "model_websocket_ping_interval_seconds": 10,
        "model_websocket_ping_timeout_seconds": 20,
        "model_http_read_timeout": "outer_task_deadline",
        "raw_runtime_log_sink": "no_public_bounded_redacting_callback",
        "observed_transport_timeouts": "only_when_reported_in_safe_error_evidence",
        "jsonrpc_default_timeout": "no_deadline" if sdk == "1.0.13" else "unknown",
        "app_stop_timeout_seconds": 5,
        "sdk_shutdown_timeout_seconds": 10 if sdk == "1.0.13" else None,
        "sdk_process_exit_timeout_seconds": 5 if sdk == "1.0.13" else None,
    }


def capture_runtime_identity(wrapper, emit):
    """Hash the actual validated binaries once per file stat, outside processing."""

    def collect():
        try:
            files = []
            for path in (Path(wrapper), Path(wrapper).with_name("runtime.node")):
                stat = path.stat()
                key = (str(path), stat.st_size, stat.st_mtime_ns)
                with _IDENTITY_LOCK:
                    digest = _IDENTITIES.get(key)
                if digest is None:
                    with path.open("rb") as source:
                        digest = hashlib.file_digest(source, "sha256").hexdigest()
                    with _IDENTITY_LOCK:
                        if len(_IDENTITIES) >= 16:
                            _IDENTITIES.clear()
                        _IDENTITIES[key] = digest
                files.append(
                    {
                        "kind": "wrapper" if path == Path(wrapper) else "runtime_library",
                        "size_bytes": stat.st_size,
                        "sha256": digest,
                    }
                )
            emit("runtime.identity", {"runtime": {**runtime_capabilities(), "binaries": files}})
        except Exception:
            try:
                emit("runtime.identity", {"runtime": {"binary_identity": "unavailable"}})
            except Exception:
                pass

    try:
        context = contextvars.copy_context()
        threading.Thread(
            target=context.run, args=(collect,), name="mae-runtime-identity", daemon=True
        ).start()
    except Exception:
        pass


def sampling_options(environ=None):
    env = os.environ if environ is None else environ
    enabled = str(env.get("MAE_DIAGNOSTICS_RESOURCES", "1")).strip().lower() not in {
        "0",
        "false",
        "off",
    }
    try:
        interval = float(env.get("MAE_DIAGNOSTICS_RESOURCE_INTERVAL_SECONDS", "15"))
        if not math.isfinite(interval):
            interval = 15.0
    except (TypeError, ValueError):
        interval = 15.0
    return enabled, min(300.0, max(5.0, interval))


class _WindowsProcesses:
    """Documented Win32 read-only queries; retained handles reveal observed exits."""

    def __init__(self):
        from ctypes import wintypes as wt

        self.wt = wt
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        self.kernel.OpenProcess.restype = wt.HANDLE
        self.kernel.CloseHandle.argtypes = [wt.HANDLE]
        self.kernel.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        self.kernel.CreateToolhelp32Snapshot.restype = wt.HANDLE
        self.kernel.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
        self.kernel.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        self.kernel.GetProcessHandleCount.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        self.psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD]
        self.handles = {}

        class Entry(ctypes.Structure):
            _fields_ = [
                ("size", wt.DWORD),
                ("usage", wt.DWORD),
                ("pid", wt.DWORD),
                ("heap", ctypes.c_size_t),
                ("module", wt.DWORD),
                ("threads", wt.DWORD),
                ("ppid", wt.DWORD),
                ("priority", wt.LONG),
                ("flags", wt.DWORD),
                ("name", wt.WCHAR * 260),
            ]

        class Memory(ctypes.Structure):
            _fields_ = [("size", wt.DWORD), ("faults", wt.DWORD)] + [
                (name, ctypes.c_size_t)
                for name in (
                    "peak_rss",
                    "rss",
                    "peak_paged",
                    "paged",
                    "peak_nonpaged",
                    "nonpaged",
                    "pagefile",
                    "peak_pagefile",
                    "private",
                )
            ]

        self.Entry, self.Memory = Entry, Memory
        self.kernel.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(Entry)]
        self.kernel.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(Entry)]

    def table(self):
        handle = self.kernel.CreateToolhelp32Snapshot(2, 0)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError("Process snapshot unavailable")
        result = {}
        try:
            entry = self.Entry()
            entry.size = ctypes.sizeof(entry)
            present = self.kernel.Process32FirstW(handle, ctypes.byref(entry))
            while present:
                result[entry.pid] = {
                    "ppid": entry.ppid,
                    "name": entry.name.lower(),
                    "threads": entry.threads,
                }
                present = self.kernel.Process32NextW(handle, ctypes.byref(entry))
        finally:
            self.kernel.CloseHandle(handle)
        return result

    def read(self, pid, entry):
        handle = self.handles.get(pid)
        if not handle:
            handle = self.kernel.OpenProcess(0x1000 | 0x0010, False, pid)
            if not handle:
                raise OSError("Process query unavailable")
            self.handles[pid] = handle
        times = [self.wt.FILETIME() for _ in range(4)]
        if not self.kernel.GetProcessTimes(handle, *[ctypes.byref(value) for value in times]):
            raise OSError("Process times unavailable")
        ticks = [(value.dwHighDateTime << 32) | value.dwLowDateTime for value in times]
        code, count = self.wt.DWORD(), self.wt.DWORD()
        have_code = self.kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        memory = self.Memory()
        memory.size = ctypes.sizeof(memory)
        result = {
            **dict.fromkeys(_METRICS),
            "pid": pid,
            "started_unix_seconds": round(ticks[0] / 10_000_000 - 11644473600, 6),
            "cpu_seconds": round((ticks[2] + ticks[3]) / 10_000_000, 6),
            "threads": entry.get("threads"),
            "exit_code": code.value if have_code and code.value != 259 else None,
            "exit_observed": code.value != 259 if have_code else None,
            "exit_code_visibility": "os_handle" if have_code else "unavailable",
        }
        if self.psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.size):
            result.update(rss_bytes=memory.rss, private_bytes=memory.private)
        if self.kernel.GetProcessHandleCount(handle, ctypes.byref(count)):
            result["handles"] = count.value
        result["unavailable_metrics"] = [key for key in _METRICS if result[key] is None]
        return result

    def release(self, pid):
        handle = self.handles.pop(pid, None)
        if handle:
            self.kernel.CloseHandle(handle)

    def close(self):
        for pid in list(self.handles):
            self.release(pid)


class _LinuxProcesses:
    def table(self):
        result = {}
        for path in Path("/proc").iterdir():
            if path.name.isdigit():
                try:
                    raw = (path / "stat").read_text()
                    end = raw.rfind(")")
                    fields = raw[end + 2 :].split()
                    result[int(path.name)] = {
                        "ppid": int(fields[1]),
                        "name": raw[raw.find("(") + 1 : end],
                        "fields": fields,
                    }
                except (OSError, ValueError, IndexError):
                    pass
        return result

    def read(self, pid, entry):
        fields = entry["fields"]
        hz = os.sysconf("SC_CLK_TCK")
        return {
            **dict.fromkeys(_METRICS),
            "pid": pid,
            "started_boot_seconds": round(int(fields[19]) / hz, 6),
            "cpu_seconds": round((int(fields[11]) + int(fields[12])) / hz, 6),
            "threads": int(fields[17]),
            "rss_bytes": int(fields[21]) * os.sysconf("SC_PAGE_SIZE"),
            "exit_code": None,
            "exit_observed": None,
            "exit_code_visibility": "unavailable_without_reaping",
            "unavailable_metrics": ["private_bytes", "handles", "open_connections"],
        }

    def release(self, _pid):
        pass

    def close(self):
        pass


class RuntimeMonitor:
    """Bounded background snapshots; never wait for diagnostics in model work."""

    def __init__(self, emit, interval_seconds=None, enabled=None, backend=None):
        default_enabled, default_interval = sampling_options()
        self.enabled = default_enabled if enabled is None else bool(enabled)
        self.interval = (
            default_interval if interval_seconds is None else max(5.0, min(300.0, interval_seconds))
        )
        self.emit, self.backend = emit, backend
        self.pid = os.getpid()
        self.pending = deque(maxlen=16)
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.previous = {}
        self.maximum_processes = 64
        self.last_sample = None
        self.last_sample_time = None
        self.closed = threading.Event()

    def start(self):
        if not self.enabled:
            self._emit(
                "resource.sample",
                {"resources": {"status": "disabled", "interval_seconds": self.interval}},
            )
        elif self.thread is None:
            self.thread = threading.Thread(
                target=self._run, name="mae-resource-sampler", daemon=True
            )
            self.thread.start()

    def sample(self, reason):
        if self.enabled and not self.stopping.is_set():
            with self.lock:
                self.pending.append(
                    reason
                    if reason
                    in {
                        "baseline",
                        "start_requested",
                        "started",
                        "start_failed",
                        "pre_cleanup",
                        "post_cleanup",
                    }
                    else "boundary"
                )
            self.wake.set()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=0.1)
            if self.thread.is_alive():
                cached = dict(self.last_sample or {"status": "unavailable"})
                cached.update(
                    reason="post_cleanup",
                    snapshot_cached=True,
                    scope_ending=True,
                    cleanup_completed="unknown",
                )
                if self.last_sample_time is not None:
                    cached["observation_age_seconds"] = round(
                        time.monotonic() - self.last_sample_time, 6
                    )
                self._emit("resource.sample", {"resources": cached})
        self.closed.set()

    def _emit(self, event, payload):
        if self.closed.is_set():
            return
        try:
            self.emit(event, payload)
        except Exception:
            pass

    def _run(self):
        try:
            if self.backend is None:
                self.backend = (
                    _WindowsProcesses()
                    if os.name == "nt"
                    else _LinuxProcesses()
                    if platform.system() == "Linux"
                    else None
                )
            if self.backend is None:
                self._emit("resource.sample", {"resources": {"status": "unsupported_platform"}})
                return
            self._capture_safely("baseline")
            while True:
                self.wake.wait(self.interval)
                self.wake.clear()
                with self.lock:
                    reason = self.pending[-1] if self.pending else "periodic"
                    self.pending.clear()
                if self.stopping.is_set():
                    reason = "post_cleanup"
                self._capture_safely(reason)
                if self.stopping.is_set():
                    break
        except Exception:
            self._emit("resource.sample", {"resources": {"status": "unavailable"}})
        finally:
            if self.backend is not None:
                try:
                    self.backend.close()
                except Exception:
                    pass

    def _capture_safely(self, reason):
        try:
            self._capture(reason)
        except Exception:
            self._emit(
                "resource.sample", {"resources": {"status": "unavailable", "reason": reason}}
            )

    def _capture(self, reason):
        table = self.backend.table()
        selected = {self.pid: "application"}
        for pid, entry in table.items():
            if entry["ppid"] == self.pid and entry["name"] in _RUNTIME_NAMES:
                selected[pid] = "runtime"
        for _ in range(8):
            descendants = {
                pid: "runtime_descendant"
                for pid, entry in table.items()
                if entry["ppid"] in selected and entry["ppid"] != self.pid and pid not in selected
            }
            if not descendants:
                break
            selected.update(descendants)
        truncated = len(selected) > self.maximum_processes
        selected = dict(list(selected.items())[: self.maximum_processes])
        samples, current, exited = [], {}, set()
        for pid, role in selected.items():
            try:
                sample = {**self.backend.read(pid, table.get(pid, {})), "role": role}
                for metric in _METRICS:
                    sample.setdefault(metric, None)
                sample["unavailable_metrics"] = [
                    metric for metric in _METRICS if sample[metric] is None
                ]
                identity = (
                    pid,
                    sample.get("started_unix_seconds", sample.get("started_boot_seconds")),
                )
                samples.append(sample)
                if role != "application" and identity not in self.previous:
                    self._emit("runtime.process_observed", {"process": sample})
                if sample.get("exit_code") is not None:
                    self._emit("runtime.process_exit", {"process": sample})
                    exited.add(identity)
                    self.backend.release(pid)
                else:
                    current[identity] = sample
            except Exception:
                samples.append(
                    {
                        "pid": pid,
                        "role": role,
                        "status": "unavailable",
                        **dict.fromkeys(_METRICS),
                        "unavailable_metrics": list(_METRICS),
                        "exit_observed": None,
                        "exit_code": None,
                    }
                )
                current.update(
                    (identity, previous)
                    for identity, previous in self.previous.items()
                    if identity[0] == pid
                )
        for identity, previous in self.previous.items():
            if (
                identity not in current
                and identity not in exited
                and previous["role"] != "application"
            ):
                try:
                    final = self.backend.read(identity[0], {})
                except Exception:
                    final = {
                        "pid": identity[0],
                        "exit_code": None,
                        "exit_code_visibility": "unavailable",
                    }
                self._emit(
                    "runtime.process_no_longer_observed",
                    {"process": {**previous, **final, "observation": "no_longer_in_snapshot"}},
                )
                self.backend.release(identity[0])
        self.previous = current
        self.last_sample = {
            "status": "available",
            "reason": reason,
            "scope": "application_and_copilot_descendants",
            "interval_seconds": self.interval,
            "processes": samples,
            "process_count": len(current),
            "truncated": truncated,
            "snapshot_cached": False,
        }
        if reason == "post_cleanup":
            self.last_sample.update(
                scope_ending=self.stopping.is_set(), cleanup_completed="unknown"
            )
        self.last_sample_time = time.monotonic()
        self._emit("resource.sample", {"resources": self.last_sample})
