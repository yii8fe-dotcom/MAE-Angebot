import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.desktop_browser import DesktopBrowser


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window ownership")
def test_exit_closes_only_visible_windows_owned_by_the_app_browser(tmp_path, monkeypatch):
    from app import desktop_browser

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
    from app import desktop_browser

    executable = tmp_path / "msedge.exe"
    process = SimpleNamespace(pid=101, poll=lambda: None)
    launch = Mock(return_value=process)
    monkeypatch.setattr(desktop_browser, "browser_executable", lambda: executable)
    monkeypatch.setattr(desktop_browser.subprocess, "Popen", launch)
    browser = DesktopBrowser(tmp_path)
    browser.open("http://127.0.0.1:18191/")
    args = launch.call_args.args[0]
    assert f"--user-data-dir={tmp_path / 'browser'}" in args
    assert "--app=http://127.0.0.1:18191/" in args
    assert "--disable-background-mode" in args
    assert browser.process is process


def test_cancelled_native_exit_keeps_the_application_and_browser_open(monkeypatch):
    from app.desktop_ui import DesktopWindow

    window = DesktopWindow.__new__(DesktopWindow)
    window.root = object()
    stop = Mock()
    window.service = SimpleNamespace(
        stopping=False, busy=lambda: True, stop=stop, bridge=SimpleNamespace(stop_state="pending")
    )
    monkeypatch.setattr("app.desktop_ui.messagebox.askyesno", lambda *args, **kwargs: False)
    window.close()
    stop.assert_not_called()
    assert window.service.bridge.stop_state == "cancelled"
