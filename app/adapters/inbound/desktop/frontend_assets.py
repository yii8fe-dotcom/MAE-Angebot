"""Verify the shipped browser bundle without a JavaScript runtime or package manager."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath

from app.infrastructure.paths import resource_root

# Browser sources live in their own folder of the checkout.
FRONTEND = "frontend"


def source_files(root: Path) -> list[Path]:
    frontend = root / FRONTEND
    files = [
        frontend / "index.html",
        frontend / "tsconfig.json",
        root / "config/frontend-build.lock.json",
        root / "scripts/build_frontend.py",
    ]
    files.extend(
        path
        for path in (frontend / "src").rglob("*")
        if path.is_file()
        and "__tests__" not in path.parts
        and ".test." not in path.name
        and ".spec." not in path.name
    )
    return sorted(files, key=lambda path: path.relative_to(root).as_posix())


def source_digest(root: Path) -> str:
    # Git may check text out as CRLF on Windows. That must not trigger a rebuild
    # of an otherwise identical shipped bundle on a fresh clone.
    sources = {
        path.relative_to(root).as_posix(): hashlib.sha256(
            path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        ).hexdigest()
        for path in source_files(root)
    }
    encoded = json.dumps(sources, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def verify_bundle(root: Path, check_sources: bool = True) -> Path:
    web = root / "web"
    try:
        manifest = json.loads((web / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("schema_version") != 1:
            raise ValueError("Unbekannte Version des Oberflächenpakets.")
        files = manifest["files"]
        if not isinstance(files, dict) or "index.html" not in files:
            raise ValueError("Das Oberflächenpaket enthält keinen gültigen Einstiegspunkt.")
        actual = {
            p.relative_to(web).as_posix()
            for p in web.rglob("*")
            if p.is_file() and p != web / "manifest.json"
        }
        if actual != set(files):
            raise ValueError("Dateiliste des Oberflächenpakets stimmt nicht überein.")
        for name, expected in files.items():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name:
                raise ValueError("Ungültiger Dateipfad im Oberflächenpaket.")
            target = web / name
            if not target.resolve().is_relative_to(web.resolve()):
                raise ValueError("Die Oberflächendatei liegt außerhalb des Pakets.")
            if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                raise ValueError(f"Oberflächendatei fehlt oder wurde verändert: {name}")
        if check_sources and manifest["source_sha256"] != source_digest(root):
            raise ValueError("Die Oberfläche muss nach den Quellcodeänderungen neu gebaut werden.")
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(
            "Das mitgelieferte Oberflächenpaket fehlt oder ist unvollständig. "
            "Mit 'uv run python scripts/build_frontend.py' ohne Node.js neu bauen."
        ) from exc
    return web


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=resource_root())
    args = parser.parse_args()
    try:
        verify_bundle(args.root.resolve())
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print("Mitgelieferte Oberfläche geprüft; kein Node.js erforderlich.")


if __name__ == "__main__":
    main()
