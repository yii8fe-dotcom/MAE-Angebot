"""Small native launcher and setup dialog; no terminal or IDE is required."""

import logging
import os
import queue
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from app.infrastructure.paths import resource_root

TOKEN_URL = (
    "https://github.com/settings/personal-access-tokens/new?name=MAE-Agent"
    "&description=Lokaler+MAE-Angebotsvergleich&expires_in=30&copilot_requests=write"
)
AUTH_HELP = "https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/authenticate"


class DesktopWindow:
    def __init__(self, service, lock, *, open_browser=True):
        self.service, self.lock = service, lock
        self.open_browser = open_browser
        self.published = False
        self.settings_window = None
        self.events = queue.Queue()
        self.root = tk.Tk()
        self.root.title("MAE Agent")
        self.root.geometry("520x355")
        self.root.minsize(490, 345)
        self.root.configure(bg="#f5f8fb")
        icon = resource_root() / "public" / "mae-agent.ico"
        if icon.is_file():
            self.root.iconbitmap(str(icon))
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.report_callback_exception = self.callback_error
        style = ttk.Style(self.root)
        style.theme_use("vista")
        style.configure("TButton", padding=(10, 7), font=("Segoe UI", 10))
        style.configure("TLabel", font=("Segoe UI", 10))
        pane = ttk.Frame(self.root, padding=24)
        pane.pack(fill="both", expand=True)
        ttk.Label(pane, text="MAE / agent", font=("Segoe UI", 23, "bold")).pack(anchor="w")
        ttk.Label(pane, text="Technische Angebote einfach vergleichen.").pack(
            anchor="w", pady=(4, 20)
        )
        self.status = tk.StringVar(value="Die Anwendung wird gestartet …")
        ttk.Label(pane, textvariable=self.status, wraplength=450).pack(anchor="w", pady=(0, 15))
        self.launch = ttk.Button(
            pane, text="Oberfläche öffnen", command=service.open_browser, state="disabled"
        )
        self.launch.pack(fill="x", pady=3)
        row = ttk.Frame(pane)
        row.pack(fill="x", pady=3)
        self.setup = ttk.Button(
            row, text="Zugang und Einstellungen", command=self.settings, state="disabled"
        )
        self.setup.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Datenordner", command=self.open_data).pack(side="right", padx=(8, 0))
        ttk.Button(pane, text="Anwendung beenden", command=self.close).pack(fill="x", pady=3)
        ttk.Label(
            pane,
            text="Mit X blendest du dieses Startfenster aus. Die Hauptseite bleibt geöffnet. "
            "Vollständig beenden geht über „Beenden“ in der Hauptseite.",
            wraplength=450,
            foreground="#627383",
        ).pack(anchor="w", pady=(10, 0))
        self.root.after(150, self.poll)

    def callback_error(self, kind, value, trace):
        logging.getLogger(__name__).error(
            "Fehler im Anwendungsfenster", exc_info=(kind, value, trace)
        )
        messagebox.showerror(
            "MAE Agent",
            "Der Schritt konnte nicht ausgeführt werden. Details stehen im Datenordner unter logs.",
            parent=self.root,
        )

    def open_data(self):
        os.startfile(self.service.settings.profile)

    def hide(self):
        if self.settings_window and self.settings_window.winfo_exists():
            # An open settings form must not disappear with its transient owner.
            self.settings_window.transient("")
        self.root.withdraw()

    def poll(self):
        service = self.service
        if service.ready and not self.published:
            self.lock.publish(service.bridge)
            self.published = True
            self.launch.configure(state="normal")
            self.setup.configure(state="normal")
            self.status.set("Bereit. Deine Projekte werden auf diesem Windows-Konto gespeichert.")
            if self.open_browser:
                service.open_browser()
        try:
            while True:
                command = service.bridge.commands.get_nowait()
                {
                    "settings": self.settings,
                    "open-data": self.open_data,
                    "open-browser": service.open_browser,
                    "stop": self.close,
                }[command]()
        except queue.Empty:
            pass
        if not service.thread.is_alive():
            if not service.stopping:
                messagebox.showerror(
                    "MAE Agent",
                    "Die Anwendung konnte nicht weiterlaufen. "
                    "Details stehen im Datenordner unter logs.",
                    parent=self.root,
                )
            self.root.destroy()
            return
        self.root.after(150, self.poll)

    def close(self):
        if self.service.stopping:
            return
        if self.service.busy() and not messagebox.askyesno(
            "MAE Agent beenden?",
            "Eine Analyse oder Chatantwort läuft. Analysen werden pausiert, "
            "Chatantworten gestoppt. Gespeicherte Ergebnisse bleiben erhalten. Jetzt beenden?",
            parent=self.root,
        ):
            self.service.bridge.stop_state = "cancelled"
            return
        self.status.set("Die Anwendung wird beendet. Ergebnisse werden gespeichert …")
        self.launch.configure(state="disabled")
        self.setup.configure(state="disabled")
        self.service.stop()

    def settings(self):
        if not self.service.ready:
            return
        if self.settings_window and self.settings_window.winfo_exists():
            self.settings_window.deiconify()
            self.settings_window.lift()
            self.settings_window.focus_force()
            return
        settings = self.service.settings.load()
        window = tk.Toplevel(self.root)
        self.settings_window = window
        window.title("MAE Agent · Zugang und Einstellungen")
        width = min(660, window.winfo_screenwidth() - 60)
        height = min(590, window.winfo_screenheight() - 100)
        window.geometry(f"{width}x{height}")
        window.minsize(min(540, width), min(380, height))
        if self.root.state() != "withdrawn":
            window.transient(self.root)
        icon = resource_root() / "public" / "mae-agent.ico"
        if icon.is_file():
            window.iconbitmap(str(icon))
        window.lift()
        window.focus_force()
        footer = ttk.Frame(window, padding=(24, 8, 24, 16))
        footer.pack(side="bottom", fill="x")
        shell = ttk.Frame(window)
        shell.pack(fill="both", expand=True)
        canvas = tk.Canvas(shell, highlightthickness=0, bg="#f0f0f0")
        scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        pane = ttk.Frame(canvas, padding=24)
        content = canvas.create_window((0, 0), window=pane, anchor="nw")
        pane.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))

        def resize(event):
            canvas.itemconfigure(content, width=event.width)
            for widget in pane.winfo_children():
                if isinstance(widget, ttk.Label):
                    widget.configure(wraplength=max(200, event.width - 48))

        canvas.bind("<Configure>", resize)
        window.bind(
            "<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units")
        )
        ttk.Label(pane, text="GitHub Copilot verbinden", font=("Segoe UI", 18, "bold")).pack(
            anchor="w"
        )
        ttk.Label(
            pane,
            text="Einmal einrichten. Danach genügt ein Doppelklick auf MAE Agent.",
            wraplength=595,
        ).pack(anchor="w", pady=(6, 14))
        ttk.Label(
            pane,
            text="1. Bei GitHub einen persönlichen Zugang erstellen. Die Vorlage "
            "wählt die Berechtigung Copilot Requests (Lesen und Schreiben). "
            "Für Firmenkonten muss dieser Zugang freigegeben sein.",
            wraplength=595,
        ).pack(anchor="w")
        ttk.Button(
            pane, text="GitHub-Zugang erstellen", command=lambda: webbrowser.open(TOKEN_URL)
        ).pack(anchor="w", pady=8)
        ttk.Label(
            pane,
            text="2. Den von GitHub angezeigten Token kopieren und hier einfügen.",
            wraplength=595,
        ).pack(anchor="w", pady=(6, 4))
        token = tk.StringVar()
        entry = ttk.Entry(pane, textvariable=token, show="•")
        entry.pack(fill="x")
        ttk.Label(
            pane,
            text="Zugang gespeichert. Leer lassen, um ihn beizubehalten."
            if settings["token"]
            else "Noch kein Zugang gespeichert. Die Demo funktioniert auch ohne Zugang.",
            wraplength=595,
            foreground="#627383",
        ).pack(anchor="w", pady=(4, 10))
        ttk.Label(
            pane,
            text="Der Token wird durch Windows verschlüsselt gespeichert. "
            "Er wird nicht an die Browseroberfläche übergeben.",
            wraplength=595,
        ).pack(anchor="w")
        ttk.Separator(pane).pack(fill="x", pady=16)
        ttk.Label(
            pane, text="Optional: vorhandener PDF-Extractor", font=("Segoe UI", 11, "bold")
        ).pack(anchor="w")
        ttk.Label(
            pane,
            text="Für normales Lesen über Copilot bleiben diese Angaben leer. "
            "Ein eigener PDF-Extractor muss separat laufen.",
            wraplength=595,
        ).pack(anchor="w", pady=(4, 6))
        url = tk.StringVar(value=settings["extractor_url"])
        ttk.Entry(pane, textvariable=url).pack(fill="x", pady=3)
        ttk.Label(pane, text="Beispiel: http://127.0.0.1:8001", foreground="#627383").pack(
            anchor="w"
        )
        model = tk.StringVar(value=settings["extractor_model"])
        ttk.Combobox(
            pane, textvariable=model, values=("navidc", "paddleocr-vl-1.6"), state="readonly"
        ).pack(fill="x", pady=6)
        feedback = tk.StringVar()
        feedback_label = ttk.Label(footer, textvariable=feedback, wraplength=595)
        feedback_label.pack(anchor="w", pady=(0, 8))
        footer.bind(
            "<Configure>",
            lambda event: feedback_label.configure(wraplength=max(200, event.width - 48)),
        )
        buttons = ttk.Frame(footer)
        buttons.pack(fill="x")
        pending = None

        def finish():
            if not window.winfo_exists():
                return
            if not pending.done():
                window.after(100, finish)
                return
            try:
                result = pending.result()
            except Exception:
                logging.getLogger(__name__).exception("Verbindungsprüfung fehlgeschlagen")
                result = {"connected": False, "message": "Die Verbindungsprüfung wurde beendet."}
            verdict = (result.get("trace") or {}).get("verdict") or {}
            feedback.set(
                result["message"]
                if result["connected"] or not verdict.get("cause")
                else f"Nicht verbunden.\n\nUrsache: {verdict['cause']}\n\n"
                f"Behebung: {verdict['fix']}\n\n"
                "Das vollständige Prüfprotokoll steht in MAE unter „Copilot verbinden“ und im Diagnose-Export."
            )
            save.configure(state="normal")
            remove.configure(state="normal")
            token.set("")
            self.status.set(
                "Copilot verbunden. Wähle in der Oberfläche ein Modell."
                if result["connected"]
                else "Einstellungen gespeichert. Copilot noch nicht verbunden."
            )

        def persist(remove_token=False):
            nonlocal pending
            try:
                current = self.service.settings.load()
                value = "" if remove_token else token.get().strip() or current["token"]
                self.service.configure(value, url.get(), model.get())
            except (ValueError, OSError) as exc:
                feedback.set(
                    str(exc)
                    if isinstance(exc, ValueError)
                    else "Einstellungen konnten nicht gespeichert werden."
                )
                return
            token.set("")
            feedback.set("Gespeichert. Die Copilot-Verbindung wird geprüft …")
            save.configure(state="disabled")
            remove.configure(state="disabled")
            pending = self.service.check_connection()
            window.after(100, finish)

        save = ttk.Button(buttons, text="Speichern und Verbindung prüfen", command=persist)
        save.pack(side="left")
        remove = ttk.Button(buttons, text="Zugang entfernen", command=lambda: persist(True))
        remove.pack(side="left", padx=8)
        ttk.Button(
            pane, text="Einrichtungshilfe öffnen", command=lambda: webbrowser.open(AUTH_HELP)
        ).pack(anchor="w", pady=8)

    def run(self):
        self.root.mainloop()
