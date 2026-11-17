"""Own the app's browser window without touching the user's browser session."""

import ctypes
import logging
import os
import subprocess
import threading
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path

# A cold Edge/Chrome start with a fresh profile may take several seconds.
STARTUP_WATCH_SECONDS = 20.0
# After a clean exit the window may belong to our already running browser.
HANDOFF_SECONDS = 3.0
POLL_SECONDS = 0.25


def _registered_executable(name):
    """Browsers installed outside the usual folders register under App Paths."""
    try:
        import winreg
    except ImportError:
        return None
    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                value, _ = winreg.QueryValueEx(key, None)
        except OSError:
            continue
        candidate = Path(str(value).strip().strip('"'))
        if candidate.name.lower() == name and candidate.is_file():
            return candidate
    return None


def browser_executable():
    for vendor, name in (("Microsoft/Edge", "msedge.exe"), ("Google/Chrome", "chrome.exe")):
        for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            if base := os.environ.get(variable):
                candidate = Path(base) / vendor / "Application" / name
                if candidate.is_file():
                    return candidate
        if registered := _registered_executable(name):
            return registered
    return None


class DesktopBrowser:
    def __init__(self, profile: Path):
        self.profile = profile / "browser"
        self.process = None
        # Set once the app window could not be shown; later opens use the default browser.
        self.app_window_failed = False
        self.watch_seconds = STARTUP_WATCH_SECONDS
        self.handoff_seconds = HANDOFF_SECONDS

    def windows(self):
        if self.process is None or self.process.poll() is not None:
            return []
        user = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        found = []

        @callback_type
        def collect(window, _data):
            identifier = wintypes.DWORD()
            user.GetWindowThreadProcessId(window, ctypes.byref(identifier))
            if identifier.value == self.process.pid and user.IsWindowVisible(window):
                found.append(window)
            return True

        user.EnumWindows(collect, 0)
        return found

    def open(self, url: str):
        windows = self.windows()
        if windows:
            user = ctypes.WinDLL("user32", use_last_error=True)
            user.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
            user.SetForegroundWindow.argtypes = [wintypes.HWND]
            user.ShowWindowAsync(windows[0], 9)
            user.SetForegroundWindow(windows[0])
            return
        executable = None if self.app_window_failed else browser_executable()
        if executable is None:
            webbrowser.open(url)
            return
        try:
            process = subprocess.Popen(
                [
                    str(executable),
                    f"--user-data-dir={self.profile}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-mode",
                    f"--app={url}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            logging.getLogger(__name__).warning("Anwendungsbrowser konnte nicht geöffnet werden.")
            self.app_window_failed = True
            webbrowser.open(url)
            return
        # A second invocation may hand the new window to the original process.
        if self.process is None or self.process.poll() is not None:
            self.process = process
        threading.Thread(
            target=self._watch_start, args=(process, url), name="mae-browser-start", daemon=True
        ).start()

    def _watch_start(self, process, url):
        """Fall back to the default browser if the launched browser dies without a window.

        A browser that is still starting after the watch period is left alone, so the
        user never gets a second interface next to a slow app window.
        """
        deadline = time.monotonic() + self.watch_seconds
        while not self.windows():
            if process.poll() is not None:
                break
            if time.monotonic() >= deadline:
                return
            time.sleep(POLL_SECONDS)
        else:
            return
        handoff = time.monotonic() + self.handoff_seconds
        while time.monotonic() < handoff:
            if self.windows():
                return
            time.sleep(POLL_SECONDS)
        if self.windows():
            return
        logging.getLogger(__name__).warning(
            "Anwendungsbrowser wurde ohne Fenster beendet (Code %s); "
            "die Oberfläche wird im Standardbrowser geöffnet.",
            getattr(process, "returncode", None),
        )
        self.app_window_failed = True
        webbrowser.open(url)

    def close(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        for window in self.windows():
            user.PostMessageW(window, 0x0010, 0, 0)  # WM_CLOSE, only our own process.
