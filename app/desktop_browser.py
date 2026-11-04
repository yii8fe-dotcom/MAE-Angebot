"""Own the app's browser window without touching the user's browser session."""

import ctypes
import logging
import os
import subprocess
import webbrowser
from ctypes import wintypes
from pathlib import Path


def browser_executable():
    for vendor in ("Microsoft/Edge", "Google/Chrome"):
        name = "msedge.exe" if vendor.startswith("Microsoft") else "chrome.exe"
        for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            if base := os.environ.get(variable):
                candidate = Path(base) / vendor / "Application" / name
                if candidate.is_file():
                    return candidate
    return None


class DesktopBrowser:
    def __init__(self, profile: Path):
        self.profile = profile / "browser"
        self.process = None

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
        executable = browser_executable()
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
            # A second invocation may hand the new window to the original process.
            if self.process is None or self.process.poll() is not None:
                self.process = process
        except OSError:
            logging.getLogger(__name__).warning("Anwendungsbrowser konnte nicht geöffnet werden.")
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
