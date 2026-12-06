"""Windows executable entry point. No uv, shell, or developer environment at runtime."""

import argparse
import json
import logging
import queue
import time
from pathlib import Path

from app.bootstrap import wire
from app.infrastructure.paths import desktop_profile, resource_root


def older_instance_notice(running: str | None, own: str | None) -> str | None:
    """A warning when a second start only reaches a different, still running release."""
    if not own or running == own:
        return None
    return (
        f"Auf diesem Computer läuft noch MAE Agent {running or 'in einer älteren Version'} "
        f"im Hintergrund. Geöffnet wurde diese laufende Version, nicht {own}.\n\n"
        "Bitte in der Hauptseite „Beenden“ wählen und MAE Agent danach neu starten."
    )


def main():
    wire()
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
        from app.support.job_diagnosis import run_job_diagnosis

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
        from app.support.provider_probe import ProbeOptions, run_probe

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
        from app.adapters.inbound.desktop.desktop_diagnostics import self_test

        result = self_test()
        if args.result:
            args.result.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return 0 if result["ok"] else 1
    lock = service = None
    try:
        from app.adapters.inbound.desktop.desktop_runtime import (
            DesktopServer,
            InstanceLock,
            configure_logging,
            prepare,
        )

        profile = args.profile_dir.resolve()
        lock = InstanceLock(profile)
        if not lock.acquire():
            if not args.no_browser:
                lock.open_existing()
            else:
                lock.existing_url()
            from app.infrastructure.release import release_version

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
        from app.adapters.inbound.desktop.frontend_assets import verify_bundle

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
        from app.adapters.inbound.desktop.desktop_ui import DesktopWindow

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
