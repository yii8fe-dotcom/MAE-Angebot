import json
import os
import sys
import threading

import pytest

from app.adapters.inbound.api.desktop_bridge import DesktopBridge
from app.adapters.inbound.desktop.desktop_settings import SettingsStore, validate_extractor

TOKEN = "github_pat_" + "a" * 64


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user DPAPI")
def test_settings_encrypt_roundtrip_and_do_not_keep_plaintext(tmp_path, monkeypatch):
    store = SettingsStore(tmp_path)
    store.save(TOKEN, "http://127.0.0.1:8001", "paddleocr-vl-1.6")
    assert TOKEN not in store.path.read_text()
    assert store.load()["token"] == TOKEN
    assert not list(tmp_path.glob("*.tmp"))
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "another-account")
    monkeypatch.setenv("PDF_EXTRACTOR_URL", "https://invalid.example")
    monkeypatch.setenv("PDF_EXTRACTOR_MODEL", "navidc")
    store.apply()
    assert os.environ["COPILOT_GITHUB_TOKEN"] == TOKEN
    assert os.environ["PDF_EXTRACTOR_MODEL"] == "paddleocr-vl-1.6"
    store.save("")
    store.apply()
    assert "COPILOT_GITHUB_TOKEN" not in os.environ
    assert "PDF_EXTRACTOR_URL" not in os.environ


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user DPAPI")
def test_rejected_settings_preserve_the_previous_credential(tmp_path):
    store = SettingsStore(tmp_path)
    store.save(TOKEN)
    original = store.path.read_bytes()
    with pytest.raises(ValueError, match="Token|token"):
        store.save("not-a-token")
    with pytest.raises(ValueError, match="lokale Adresse"):
        store.save(TOKEN, "http://example.com:8001")
    assert store.path.read_bytes() == original
    assert store.load()["token"] == TOKEN


def test_corrupt_settings_are_not_silently_overwritten(tmp_path):
    store = SettingsStore(tmp_path)
    store.path.write_text('{"schema":99}', encoding="utf-8")
    with pytest.raises(ValueError, match="Einstellungen"):
        store.load()
    assert json.loads(store.path.read_text())["schema"] == 99


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://localhost:8001@evil.example",
        "http://127.0.0.1:80",
        "http://127.0.0.1:8001/path",
        "http://127.0.0.1:8001?secret=x",
        "file:///C:/data",
    ],
)
def test_extractor_settings_only_allow_a_local_service(url):
    with pytest.raises(ValueError, match="lokale Adresse"):
        validate_extractor(url, "navidc")


def test_desktop_api_requires_instance_cookie_and_rejects_foreign_origin(
    client, monkeypatch, tmp_path
):
    bridge = DesktopBridge(SettingsStore(tmp_path), 18191)
    monkeypatch.setattr(client.app.state, "desktop", bridge, raising=False)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/projects").status_code == 403
    assert client.get("/desktop/open/wrong-key").status_code == 404
    opened = client.get(f"/desktop/open/{bridge.secret}", follow_redirects=False)
    assert opened.status_code == 303
    assert "HttpOnly" in opened.headers["set-cookie"]
    assert "SameSite=strict" in opened.headers["set-cookie"]
    assert client.get("/api/desktop/status").json()["desktop"] is True
    assert client.get("/api/projects").status_code == 200
    assert (
        client.post(
            "/api/desktop/action/settings", headers={"origin": "https://foreign.example"}
        ).status_code
        == 403
    )
    assert bridge.commands.empty()
    assert client.post("/api/desktop/action/settings").status_code == 202
    assert bridge.commands.get_nowait() == "settings"
    assert "secret" not in client.get("/api/desktop/status").text
    assert client.post("/api/desktop/action/arbitrary-program").status_code == 422


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file locking")
def test_single_instance_lock_can_be_reacquired_after_exit(tmp_path):
    from app.adapters.inbound.desktop.desktop_runtime import InstanceLock

    first, second = InstanceLock(tmp_path), InstanceLock(tmp_path)
    assert first.acquire()
    try:
        assert not second.acquire()
    finally:
        first.close()
    assert second.acquire()
    second.close()


def test_packaged_resources_and_user_data_are_separate(tmp_path, monkeypatch):
    from app.infrastructure.paths import desktop_profile, resource_root

    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    assert resource_root() == tmp_path / "bundle"
    assert desktop_profile() == tmp_path / "user" / "MAE-Agent"


def test_existing_profile_keeps_projects_and_settings_after_rename(tmp_path, monkeypatch):
    from app.infrastructure.paths import desktop_profile

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    legacy = tmp_path / "MEA-Agent"
    legacy.mkdir()
    settings = legacy / "settings.json"
    settings.write_bytes(b'{"encrypted_token":"existing-DPAPI-payload"}')
    assert desktop_profile() == legacy
    assert (desktop_profile() / "settings.json").read_bytes() == settings.read_bytes()
    assert not (tmp_path / "MAE-Agent").exists()
    current = tmp_path / "MAE-Agent"
    current.mkdir()
    assert desktop_profile() == current
    assert settings.is_file()


def test_data_directory_supports_existing_configuration_and_prefers_mae(tmp_path, monkeypatch):
    from app.infrastructure.paths import data_directory

    monkeypatch.delenv("MAE_DATA_DIR", raising=False)
    monkeypatch.setenv("MEA_DATA_DIR", str(tmp_path / "existing"))
    assert data_directory() == tmp_path / "existing"
    monkeypatch.setenv("MAE_DATA_DIR", str(tmp_path / "configured"))
    assert data_directory() == tmp_path / "configured"


def test_other_github_tools_settings_never_reach_the_copilot_runtime(monkeypatch):
    from app.adapters.inbound.desktop.desktop_runtime import drop_foreign_github_environment

    foreign = {
        "GH_HOST": "github.example.internal",
        "COPILOT_GH_HOST": "github.example.internal",
        "GITHUB_SERVER_URL": "https://github.example.internal",
        "GH_TOKEN": "other-tool-credential",
        "GITHUB_TOKEN": "other-tool-credential",
        "COPILOT_GITHUB_TOKEN": "inherited-credential",
        "COPILOT_RUNTIME_PROVIDER_LIB": "C:/elsewhere/runtime.node",
    }
    kept = {
        "HTTPS_PROXY": "http://proxy.example:8080",
        "COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES": "1",
    }
    for key, value in {**foreign, **kept}.items():
        monkeypatch.setenv(key, value)
    removed = drop_foreign_github_environment()
    assert set(removed) == set(foreign)
    assert all(key not in os.environ for key in foreign)
    assert all(os.environ[key] == value for key, value in kept.items())
    assert "other-tool-credential" not in " ".join(removed)


@pytest.mark.parametrize(
    "running, own, warned",
    [
        ("v0.1.13", "v0.1.14", True),
        (None, "v0.1.14", True),
        ("v0.1.14", "v0.1.14", False),
        ("v0.1.13", None, False),
    ],
)
def test_a_second_start_warns_when_an_older_release_still_runs(running, own, warned):
    from app.adapters.inbound.desktop.desktop import older_instance_notice

    notice = older_instance_notice(running, own)
    assert bool(notice) is warned
    if notice:
        assert own in notice and "Beenden" in notice


def test_runtime_permission_error_is_explained_without_exposing_paths():
    from app.adapters.outbound.copilot.copilot_adapter import friendly_error

    assert "Windows" in friendly_error(PermissionError("private-path"))
    assert "private-path" not in friendly_error(PermissionError("private-path"))


@pytest.mark.parametrize("decision,close_window", [("cancelled", False), ("stopping", True)])
def test_browser_closes_only_after_native_exit_confirmation(
    client, monkeypatch, tmp_path, decision, close_window
):
    bridge = DesktopBridge(SettingsStore(tmp_path), 18191)
    monkeypatch.setattr(client.app.state, "desktop", bridge, raising=False)
    client.get(f"/desktop/open/{bridge.secret}")

    def answer():
        assert bridge.commands.get(timeout=5) == "stop"
        assert bridge.stop_state == "pending"
        bridge.stop_state = decision

    worker = threading.Thread(target=answer)
    worker.start()
    try:
        response = client.post("/api/desktop/action/stop")
        assert response.status_code == 202
        assert response.json() == {"queued": True, "close_window": close_window, "pending": False}
        assert bridge.commands.empty()
    finally:
        worker.join(timeout=5)


def test_reopen_is_authenticated_and_routed_to_the_owned_browser(client, monkeypatch, tmp_path):
    bridge = DesktopBridge(SettingsStore(tmp_path), 18191)
    monkeypatch.setattr(client.app.state, "desktop", bridge, raising=False)
    assert client.post("/api/desktop/action/open-browser").status_code == 403
    client.get(f"/desktop/open/{bridge.secret}")
    assert client.post("/api/desktop/action/open-browser").status_code == 202
    assert bridge.commands.get_nowait() == "open-browser"
