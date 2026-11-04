"""Verify and open a recorded comparison without requesting model inference."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.portable_run import (
    DEFAULT_BUNDLE,
    digest,
    extract_data,
    filesystem_path,
    safe_path,
    verify_bundle,
)

__all__ = ["DEFAULT_BUNDLE", "digest", "prepare_profile", "safe_path", "verify_bundle"]


def prepare_profile(bundle, profile):
    bundle, profile = bundle.resolve(), profile.resolve()
    manifest, raw = verify_bundle(bundle)
    identity = {
        "archive_sha256": manifest["files"][manifest["archive"]]["sha256"],
        "project_id": manifest["project_id"],
        "run_id": manifest["run_id"],
    }
    marker = profile / "saved-run.json"
    if profile.exists():
        if not marker.is_file() or json.loads(marker.read_text(encoding="utf-8")) != identity:
            raise ValueError("Der Profilordner gehört nicht zu diesem Lauf. Neuen Ordner wählen.")
        if not (profile / "data/projects.sqlite3").is_file():
            raise ValueError("Das gespeicherte Profil ist unvollständig. Neuen Ordner wählen.")
        return manifest, False

    from app.store import ProjectStore

    profile.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".mae-restore-", dir=profile.parent))
    try:
        extract_data(bundle, manifest, raw, stage / "data")
        store = ProjectStore(filesystem_path(stage / "data"))
        stored = store.get(manifest["project_id"])
        stored.name = manifest["display_name"]
        store.save(stored)
        (stage / "saved-run.json").write_text(
            json.dumps(identity, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        stage.rename(profile)
    finally:
        if stage.exists():
            # Only remove the temporary directory created above, never a user profile.
            if stage.resolve().parent != profile.parent or not stage.name.startswith(
                ".mae-restore-"
            ):
                raise ValueError("Unerwarteter temporärer Profilpfad.")
            shutil.rmtree(filesystem_path(stage))
    return manifest, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE)
    parser.add_argument("--profile", type=Path, default=ROOT / ".local/saved-runs/adler-2026-09-22")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.verify_only:
        manifest, _ = verify_bundle(args.bundle.resolve())
        print(f"Archiv und Eingabedokumente geprüft: {manifest['display_name']}")
        return 0
    manifest, created = prepare_profile(args.bundle, args.profile)
    print(
        json.dumps(
            {
                "project": manifest["display_name"],
                "profile": str(args.profile.resolve()),
                "restored": created,
                "model_calls_started": 0,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if args.prepare_only:
        return 0
    command = [
        sys.executable,
        str(ROOT / "desktop_entry.py"),
        "--profile-dir",
        str(filesystem_path(args.profile)),
    ]
    if args.headless:
        command.append("--headless")
    if args.no_browser:
        command.append("--no-browser")
    return subprocess.call(command, cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
