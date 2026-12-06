import sys
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows desktop layout and lifecycle")
def test_desktop_layout_and_hidden_launcher_controls(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    from app.adapters.inbound.desktop.desktop_settings import SettingsStore
    from app.adapters.inbound.desktop.desktop_ui import DesktopWindow

    stop = Mock()
    service = SimpleNamespace(
        settings=SettingsStore(tmp_path),
        ready=True,
        stopping=False,
        open_browser=Mock(),
        busy=lambda: True,
        stop=stop,
        bridge=SimpleNamespace(commands=Queue()),
        thread=SimpleNamespace(is_alive=lambda: True),
    )
    monkeypatch.setattr(
        "app.adapters.inbound.desktop.desktop_ui.messagebox.askyesno",
        lambda *args, **kwargs: pytest.fail("Hiding the launcher must not ask to stop work"),
    )
    # Exercise the lifecycle with one real Tk interpreter, as in the application.
    window = DesktopWindow(
        service, SimpleNamespace(publish=lambda _bridge: None), open_browser=False
    )
    try:
        window.root.update()
        window.settings()
        setup = window.settings_window
        setup.geometry("540x380")
        setup.update_idletasks()

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        widgets = list(descendants(setup))
        canvas = next(widget for widget in widgets if isinstance(widget, tk.Canvas))
        save = next(
            widget
            for widget in widgets
            if isinstance(widget, ttk.Button)
            and widget.cget("text") == "Speichern und Verbindung prüfen"
        )
        assert canvas.yview()[1] < 1, "Long form must be scrollable"
        bottom = save.winfo_rooty() + save.winfo_height()
        assert setup.winfo_rooty() < bottom <= setup.winfo_rooty() + setup.winfo_height()
        before = save.winfo_rooty()
        canvas.yview_moveto(1)
        setup.update_idletasks()
        assert save.winfo_rooty() == before, "Save must stay fixed while fields scroll"

        # X must hide only the launcher, even with work and a settings form open.
        window.root.tk.call(window.root.protocol("WM_DELETE_WINDOW"))
        window.root.update()
        assert window.root.state() == "withdrawn"
        assert setup.winfo_viewable()
        assert service.ready and service.thread.is_alive()
        stop.assert_not_called()
        service.open_browser.assert_not_called()
        setup.destroy()
        window.root.update()

        # A main-page request must reopen settings without showing the launcher.
        service.bridge.commands.put("settings")
        window.poll()
        window.root.update()
        assert window.root.state() == "withdrawn"
        assert window.settings_window.winfo_viewable()
        window.settings_window.destroy()
        window.root.update()
        assert window.root.state() == "withdrawn"
        stop.assert_not_called()

        # Explicit Beenden from the page still stops the service.
        service.busy = lambda: False
        service.bridge.commands.put("stop")
        window.poll()
        stop.assert_called_once()
    finally:
        window.root.destroy()
