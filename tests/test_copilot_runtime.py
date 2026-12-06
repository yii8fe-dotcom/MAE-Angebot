import sys
from pathlib import Path

import pytest

from app.adapters.outbound.copilot import copilot_adapter


def native_bytes():
    if sys.platform == "win32":
        header = bytearray(64)
        header[:2] = b"MZ"
        header[60:64] = (64).to_bytes(4, "little")
        return bytes(header) + b"PE\0\0" + bytes(32)
    if sys.platform.startswith("linux"):
        return b"\x7fELF" + bytes(96)
    return b"\xcf\xfa\xed\xfe" + bytes(96)


def native_pair(tmp_path):
    name = "copilot-runtime.exe" if sys.platform == "win32" else "copilot-runtime"
    wrapper = tmp_path / name
    wrapper.write_bytes(native_bytes())
    wrapper.with_name("runtime.node").write_bytes(native_bytes())
    return wrapper


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.delenv("COPILOT_CLI_PATH", raising=False)
    monkeypatch.delenv("COPILOT_SDK_DEFAULT_CONNECTION", raising=False)

    def no_implicit_download(*_args, **_kwargs):
        pytest.fail("Offline tests must not download or start a runtime")

    monkeypatch.setattr("copilot._cli_download.ensure_runtime_wrapper", no_implicit_download)


@pytest.mark.parametrize(
    "name",
    [
        "node",
        "node.exe",
        "nodejs.exe",
        "npm.cmd",
        "npx.cmd",
        "copilot.js",
        "copilot.JS",
        "copilot.mjs",
        "copilot.cjs",
        "copilot.cmd",
        "copilot.bat",
        "copilot.ps1",
        "copilot.exe",
    ],
)
def test_script_and_node_entrypoints_rejected_before_download_or_start(tmp_path, monkeypatch, name):
    monkeypatch.setenv("COPILOT_CLI_PATH", str(tmp_path / "SECRET-NOT-FOR-ERROR" / name))
    with pytest.raises(ValueError, match="nicht zugelassen") as error:
        copilot_adapter.native_runtime_connection()
    assert "SECRET-NOT-FOR-ERROR" not in str(error.value)


@pytest.mark.parametrize("transport", ["inprocess", "tcp", "remote", "copilot.js"])
def test_transport_override_cannot_bypass_native_stdio_guard(monkeypatch, transport):
    monkeypatch.setenv("COPILOT_SDK_DEFAULT_CONNECTION", transport)
    with pytest.raises(ValueError, match="stdio"):
        copilot_adapter.native_runtime_connection()


def test_explicit_native_pair_uses_exact_absolute_stdio_path(tmp_path, monkeypatch):
    from copilot import StdioRuntimeConnection

    wrapper = native_pair(tmp_path)
    monkeypatch.setenv("COPILOT_CLI_PATH", str(wrapper))
    connection = copilot_adapter.native_runtime_connection()
    assert isinstance(connection, StdioRuntimeConnection)
    assert Path(connection.path) == wrapper.resolve()
    assert connection.args == ()


def test_default_sdk_native_wrapper_is_validated_before_client_construction(tmp_path, monkeypatch):
    wrapper = native_pair(tmp_path)
    monkeypatch.setattr("copilot._cli_download.ensure_runtime_wrapper", lambda: str(wrapper))
    assert copilot_adapter.native_runtime_connection().path == str(wrapper.resolve())


@pytest.mark.parametrize("defect", ["missing_library", "script_library", "script_wrapper"])
def test_renamed_scripts_and_incomplete_native_pairs_are_rejected(tmp_path, monkeypatch, defect):
    wrapper = native_pair(tmp_path)
    if defect == "missing_library":
        wrapper.with_name("runtime.node").unlink()
    elif defect == "script_library":
        wrapper.with_name("runtime.node").write_text("module.exports = {};", encoding="utf-8")
    else:
        wrapper.write_text("node copilot.js", encoding="utf-8")
    monkeypatch.setenv("COPILOT_CLI_PATH", str(wrapper))
    with pytest.raises(ValueError, match="unvollständig"):
        copilot_adapter.native_runtime_connection()


def test_relative_native_path_is_rejected(monkeypatch):
    name = "copilot-runtime.exe" if sys.platform == "win32" else "copilot-runtime"
    monkeypatch.setenv("COPILOT_CLI_PATH", name)
    with pytest.raises(ValueError, match="nicht zugelassen"):
        copilot_adapter.native_runtime_connection()


def test_new_client_receives_only_native_connection_without_start(tmp_path, monkeypatch):
    wrapper = native_pair(tmp_path)
    monkeypatch.setenv("COPILOT_CLI_PATH", str(wrapper))
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "offline-fixture-token")
    monkeypatch.setattr(copilot_adapter, "DATA_DIR", tmp_path / "data")
    calls = []

    def fake_client(**options):
        calls.append(options)
        return options

    monkeypatch.setattr("copilot.CopilotClient", fake_client)
    result = copilot_adapter.new_client()
    assert len(calls) == 1
    assert result["connection"].path == str(wrapper.resolve())
    assert result["use_logged_in_user"] is False and result["mode"] == "empty"
