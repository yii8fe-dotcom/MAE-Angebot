"""Windows executable entry point. No uv, shell, or developer environment at runtime."""

import argparse
import json
import logging
import os
import queue
import sys
import time
from pathlib import Path

from .paths import desktop_profile, resource_root

# Settings a Windows account may carry for other GitHub tools. The Copilot
# runtime reads some of them (GH_HOST/COPILOT_GH_HOST next to its token check),
# so one account could send MAE's token to another host or use another library.
_FOREIGN_GITHUB_ENVIRONMENT = (
    "GH_HOST",
    "COPILOT_GH_HOST",
    "GITHUB_SERVER_URL",
    "GITHUB_API_URL",
    "COPILOT_API_URL",
    "COPILOT_DEBUG_GITHUB_API_URL",
    "COPILOT_RUNTIME_PROVIDER_LIB",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


def drop_foreign_github_environment() -> list[str]:
    """Remove other tools' GitHub hosts and credentials; return only their names."""
    removed = [
        key
        for key in tuple(os.environ)
        if key.upper() in _FOREIGN_GITHUB_ENVIRONMENT
        or (key.upper().startswith(("COPILOT_", "GITHUB_COPILOT_")) and "TOKEN" in key.upper())
    ]
    for key in removed:
        os.environ.pop(key, None)
    return sorted(removed)


def older_instance_notice(running: str | None, own: str | None) -> str | None:
    """A warning when a second start only reaches a different, still running release."""
    if not own or running == own:
        return None
    return (
        f"Auf diesem Computer läuft noch MAE Agent {running or 'in einer älteren Version'} "
        f"im Hintergrund. Geöffnet wurde diese laufende Version, nicht {own}.\n\n"
        "Bitte in der Hauptseite „Beenden“ wählen und MAE Agent danach neu starten."
    )


def prepare(profile: Path):
    from .desktop_settings import SettingsStore

    profile.mkdir(parents=True, exist_ok=True)
    removed = drop_foreign_github_environment()
    from .connection_trace import remember_dropped_environment

    remember_dropped_environment(removed)
    if removed:
        logging.getLogger(__name__).info(
            "Nicht übernommene GitHub-Umgebungsvariablen dieses Windows-Kontos: %s",
            ", ".join(removed),
        )
    os.environ["MAE_DATA_DIR"] = str(profile / "data")
    if getattr(sys, "frozen", False):
        os.environ["COPILOT_CLI_PATH"] = str(
            resource_root() / "copilot-runtime" / "copilot-runtime.exe"
        )
        os.environ["COPILOT_SKIP_CLI_DOWNLOAD"] = "1"
        os.environ.pop("COPILOT_SDK_DEFAULT_CONNECTION", None)
    # Only this Windows application's explicitly saved credentials are used.
    SettingsStore(profile).apply()


def main():
    parser = argparse.ArgumentParser(description="MAE Agent für Windows")
    parser.add_argument("--profile-dir", type=Path, default=desktop_profile())
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--headless", action="store_true", help="Start ohne Fenster für Paketprüfungen"
    )
    support_mode = parser.add_mutually_exclusive_group()
    support_mode.add_argument("--self-test", action="store_true")
    support_mode.add_argument("--provider-probe", action="store_true")
    support_mode.add_argument("--job-diagnosis", choices=("inspect", "validate", "replay"))
    parser.add_argument("--project-id")
    parser.add_argument("--job-id")
    parser.add_argument("--capture-id")
    parser.add_argument("--probe-model")
    parser.add_argument(
        "--probe-effort",
        choices=("default", "none", "minimal", "low", "medium", "high", "xhigh", "max"),
    )
    parser.add_argument("--probe-context", choices=("default", "long_context"))
    parser.add_argument("--probe-count", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--probe-concurrency", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--result", type=Path)
    args = parser.parse_args()
    if args.job_diagnosis:
        if not all((args.project_id, args.job_id, args.result)) or (
            args.job_diagnosis == "validate" and not args.capture_id
        ):
            parser.error(
                "--job-diagnosis benötigt --project-id, --job-id und --result; validate außerdem --capture-id"
            )
        from .job_diagnosis import run_job_diagnosis

        return run_job_diagnosis(
            args.profile_dir,
            args.result,
            args.job_diagnosis,
            args.project_id,
            args.job_id,
            args.capture_id,
        )
    if args.provider_probe:
        if not all((args.probe_model, args.probe_effort, args.probe_context, args.result)):
            parser.error(
                "--provider-probe benötigt --probe-model, --probe-effort, --probe-context und --result"
            )
        from .provider_probe import ProbeOptions, run_probe

        return run_probe(
            args.profile_dir,
            args.result,
            ProbeOptions(
                args.probe_model,
                None if args.probe_effort == "default" else args.probe_effort,
                args.probe_context,
                args.probe_count,
                args.probe_concurrency,
            ),
        )
    if args.self_test:
        from .desktop_diagnostics import self_test

        result = self_test()
        if args.result:
            args.result.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return 0 if result["ok"] else 1
    lock = service = None
    try:
        from .desktop_runtime import DesktopServer, InstanceLock, configure_logging

        profile = args.profile_dir.resolve()
        lock = InstanceLock(profile)
        if not lock.acquire():
            if not args.no_browser:
                lock.open_existing()
            else:
                lock.existing_url()
            from .release import release_version

            notice = older_instance_notice(lock.existing_release, release_version())
            if notice and not args.headless:
                import tkinter as tk
                from tkinter import messagebox

                root = tk.Tk()
                root.withdraw()
                messagebox.showwarning("MAE Agent", notice, parent=root)
                root.destroy()
            return 0
        configure_logging(profile)
        prepare(profile)
        from .frontend_assets import verify_bundle

        verify_bundle(resource_root(), check_sources=False)
        service = DesktopServer(profile)
        service.start()
        if args.headless:
            published = False
            while service.thread.is_alive():
                if service.ready and not published:
                    lock.publish(service.bridge)
                    published = True
                    if not args.no_browser:
                        service.open_browser()
                try:
                    command = service.bridge.commands.get(timeout=0.15)
                    if command == "stop":
                        service.stop()
                    elif command == "open-browser":
                        service.open_browser()
                except queue.Empty:
                    pass
            return 1 if service.error else 0
        from .desktop_ui import DesktopWindow

        DesktopWindow(service, lock, open_browser=not args.no_browser).run()
        return 1 if service.error else 0
    except Exception:
        logging.getLogger(__name__).exception("MAE Agent konnte nicht gestartet werden")
        if not args.headless:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "MAE Agent",
                "Die Anwendung konnte nicht gestartet werden. "
                "Bitte das vollständige Paket verwenden. Details stehen unter "
                f"{args.profile_dir / 'logs'}.",
                parent=root,
            )
            root.destroy()
        return 1
    finally:
        if service:
            service.stop()
            while service.thread.is_alive():
                service.thread.join(timeout=0.2)
                time.sleep(0.01)
            service.browser.close()
        if lock:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
