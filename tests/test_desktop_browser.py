import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.inbound.desktop.desktop_browser import DesktopBrowser


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window ownership")
def test_exit_closes_only_visible_windows_owned_by_the_app_browser(tmp_path, monkeypatch):
    from app.adapters.inbound.desktop import desktop_browser

    browser = DesktopBrowser(tmp_path)
    browser.process = SimpleNamespace(pid=101, poll=lambda: None)
    user = SimpleNamespace(
        EnumWindows=Mock(
            side_effect=lambda callback, _: [callback(window, 0) for window in (1, 2, 3)]
        ),
        GetWindowThreadProcessId=Mock(
            side_effect=lambda window, pointer: setattr(
                pointer._obj, "value", 999 if window == 2 else 101
            )
        ),
        IsWindowVisible=Mock(side_effect=lambda window: window != 3),
        PostMessageW=Mock(),
    )
    monkeypatch.setattr(desktop_browser.ctypes, "WinDLL", lambda *args, **kwargs: user)
    browser.close()
    # Window 2 represents the user's unrelated browser, 3 a hidden helper window.
    user.PostMessageW.assert_called_once_with(1, 0x0010, 0, 0)


def test_browser_launch_has_its_own_profile_and_never_terminates_a_browser(tmp_path, monkeypatch):
    from app.adapters.inbound.desktop import desktop_browser

    executable = tmp_path / "msedge.exe"
    process = SimpleNamespace(pid=101, poll=lambda: None)
    launch = Mock(return_value=process)
    watcher = Mock()
    monkeypatch.setattr(desktop_browser, "browser_executable", lambda: executable)
    monkeypatch.setattr(desktop_browser.subprocess, "Popen", launch)
    monkeypatch.setattr(desktop_browser.threading, "Thread", watcher)
    browser = DesktopBrowser(tmp_path)
    browser.open("http://127.0.0.1:18191/")
    args = launch.call_args.args[0]
    assert f"--user-data-dir={tmp_path / 'browser'}" in args
    assert "--app=http://127.0.0.1:18191/" in args
    assert "--disable-background-mode" in args
    assert browser.process is process
    # The start is watched in the background so the UI never blocks.
    assert watcher.call_args.kwargs["args"] == (process, "http://127.0.0.1:18191/")
    assert watcher.call_args.kwargs["daemon"] is True
    watcher.return_value.start.assert_called_once_with()


def watched_browser(tmp_path, monkeypatch, windows=()):
    from app.adapters.inbound.desktop import desktop_browser

    fallback = Mock()
    monkeypatch.setattr(desktop_browser.webbrowser, "open", fallback)
    monkeypatch.setattr(desktop_browser.time, "sleep", lambda _: None)
    browser = DesktopBrowser(tmp_path)
    browser.watch_seconds = 0.05
    browser.handoff_seconds = 0
    browser.windows = Mock(side_effect=list(windows) or None, return_value=[])
    return browser, fallback


def test_crashing_app_browser_falls_back_to_the_default_browser(tmp_path, monkeypatch):
    from app.adapters.inbound.desktop import desktop_browser

    browser, fallback = watched_browser(tmp_path, monkeypatch)
    # 0x80000003: Chromium aborts during start-up and never shows a window.
    crashed = SimpleNamespace(pid=101, poll=lambda: 2147483651, returncode=2147483651)
    browser._watch_start(crashed, "http://127.0.0.1:18191/")
    fallback.assert_called_once_with("http://127.0.0.1:18191/")
    assert browser.app_window_failed

    launch = Mock()
    monkeypatch.setattr(desktop_browser.subprocess, "Popen", launch)
    monkeypatch.setattr(desktop_browser, "browser_executable", lambda: tmp_path / "msedge.exe")
    browser.open("http://127.0.0.1:18191/")
    # No second crash attempt: later opens go straight to the default browser.
    launch.assert_not_called()
    assert fallback.call_count == 2


def test_clean_handoff_to_the_running_app_window_is_not_a_failure(tmp_path, monkeypatch):
    browser, fallback = watched_browser(tmp_path, monkeypatch, windows=[[], [7]])
    handed_off = SimpleNamespace(pid=102, poll=lambda: 0, returncode=0)
    browser._watch_start(handed_off, "http://127.0.0.1:18191/")
    fallback.assert_not_called()
    assert not browser.app_window_failed


def test_slow_start_never_opens_a_second_interface(tmp_path, monkeypatch):
    browser, fallback = watched_browser(tmp_path, monkeypatch)
    starting = SimpleNamespace(pid=103, poll=lambda: None)
    browser._watch_start(starting, "http://127.0.0.1:18191/")
    fallback.assert_not_called()
    assert not browser.app_window_failed


def test_failed_launch_falls_back_immediately(tmp_path, monkeypatch):
    from app.adapters.inbound.desktop import desktop_browser

    fallback = Mock()
    monkeypatch.setattr(desktop_browser.webbrowser, "open", fallback)
    monkeypatch.setattr(desktop_browser, "browser_executable", lambda: tmp_path / "msedge.exe")
    monkeypatch.setattr(desktop_browser.subprocess, "Popen", Mock(side_effect=OSError("blocked")))
    browser = DesktopBrowser(tmp_path)
    browser.open("http://127.0.0.1:18191/")
    fallback.assert_called_once_with("http://127.0.0.1:18191/")
    assert browser.app_window_failed


def test_browser_outside_the_usual_folders_is_found_through_app_paths(tmp_path, monkeypatch):
    from app.adapters.inbound.desktop import desktop_browser

    chrome = tmp_path / "Firma" / "chrome.exe"
    chrome.parent.mkdir()
    chrome.write_bytes(b"")
    for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / "leer"))

    class Key:
        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_key(hive, path):
        if hive == "HKLM" and path.endswith("\\chrome.exe"):
            return Key(f'"{chrome}"')
        raise OSError("not registered")

    winreg = SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        HKEY_LOCAL_MACHINE="HKLM",
        OpenKey=open_key,
        QueryValueEx=lambda key, _name: (key.value, 1),
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    assert desktop_browser.browser_executable() == chrome


def test_cancelled_native_exit_keeps_the_application_and_browser_open(monkeypatch):
    from app.adapters.inbound.desktop.desktop_ui import DesktopWindow

    window = DesktopWindow.__new__(DesktopWindow)
    window.root = object()
    stop = Mock()
    window.service = SimpleNamespace(
        stopping=False, busy=lambda: True, stop=stop, bridge=SimpleNamespace(stop_state="pending")
    )
    monkeypatch.setattr(
        "app.adapters.inbound.desktop.desktop_ui.messagebox.askyesno", lambda *args, **kwargs: False
    )
    window.close()
    stop.assert_not_called()
    assert window.service.bridge.stop_state == "cancelled"
