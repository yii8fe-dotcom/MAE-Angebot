"""Check browser TypeScript with a pinned native compiler, without Node.js or npm."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_frontend import archive_for, unpack

PLATFORMS = {"win32-x64", "win32-arm64", "linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64"}


class FrontendCheckError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def native_platform() -> str:
    machine = platform.machine().lower()
    architecture = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine
    )
    key = f"{sys.platform}-{architecture}"
    if key not in PLATFORMS:
        raise FrontendCheckError(
            "unsupported_platform",
            f"No pinned native TypeScript compiler for {sys.platform}/{machine}. "
            "Supported platforms: " + ", ".join(sorted(PLATFORMS)),
        )
    return key


# Browser sources live in their own folder of the checkout.
FRONTEND = "frontend"


def source_files(root: Path) -> list[Path]:
    frontend = root / FRONTEND
    files = [frontend / "tsconfig.json", root / "config/frontend-check.lock.json"]
    for path in (frontend / "src").rglob("*"):
        if path.is_symlink():
            raise FrontendCheckError(
                "unsafe_source", "Frontend sources must not be symbolic links."
            )
        if (
            path.is_file()
            and "__tests__" not in path.parts
            and ".test." not in path.name
            and ".spec." not in path.name
        ):
            files.append(path)
    if not any(p.suffix in (".ts", ".tsx") for p in files):
        raise FrontendCheckError("missing_sources", "No browser TypeScript sources found.")
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def source_digest(root: Path) -> str:
    sources = {
        p.relative_to(root).as_posix(): hashlib.sha256(
            p.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        ).hexdigest()
        for p in source_files(root)
    }
    return hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()


def install_package(item: dict, destination: Path, cache: Path) -> None:
    unpack(archive_for(item, cache), destination, package_root=item.get("archive_root", "package"))
    metadata = json.loads((destination / "package.json").read_text(encoding="utf-8"))
    if metadata.get("name") != item["name"] or metadata.get("version") != item["version"]:
        raise FrontendCheckError(
            "package_mismatch", "A package identity differs from the check lock."
        )


def check(root: Path = ROOT) -> dict:
    root = root.resolve()
    selected = native_platform()
    lock = json.loads((root / "config/frontend-check.lock.json").read_text(encoding="utf-8"))
    if lock.get("schema_version") != 1:
        raise FrontendCheckError("invalid_lock", "Unsupported frontend check lock schema.")
    native = lock["typescript"]["platforms"].get(selected)
    if native is None:
        raise FrontendCheckError("unsupported_platform", f"No locked compiler for {selected}.")
    before = source_digest(root)
    cache = root / ".local/frontend-build"
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="check-", dir=cache) as work_name:
        work = Path(work_name).resolve()
        project = work / "project"
        project.mkdir()
        for source in source_files(root):
            if not source.is_relative_to(root / FRONTEND):
                continue  # the lock file is read in place
            target = project / source.relative_to(root / FRONTEND)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        packages = set()
        for item in lock["packages"]:
            name = item["name"]
            if not re.fullmatch(r"(?:@[a-z][a-z0-9-]*/)?[a-z][a-z0-9-]*", name) or name in packages:
                raise FrontendCheckError("invalid_lock", "Invalid or duplicate type package name.")
            packages.add(name)
            install_package(item, project / "node_modules" / name, cache)
        tool = work / "compiler"
        install_package(native, tool, cache)
        executable = (tool / native["executable"]).resolve()
        if not executable.is_relative_to(tool.resolve()) or not executable.is_file():
            raise FrontendCheckError("invalid_lock", "Native compiler path is invalid.")
        environment = os.environ.copy()
        environment.pop("NODE_PATH", None)
        environment.pop("NODE_OPTIONS", None)
        version = subprocess.run(
            [str(executable), "--version"],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
            timeout=30,
        ).stdout.strip()
        if version != f"Version {lock['typescript']['version']}":
            raise FrontendCheckError(
                "compiler_mismatch", "Native compiler version differs from lock."
            )
        result = subprocess.run(
            [
                str(executable),
                "--project",
                str(project / "tsconfig.json"),
                "--noEmit",
                "--pretty",
                "false",
                "--listFiles",
            ],
            cwd=project,
            check=False,
            capture_output=True,
            text=True,
            env=environment,
            timeout=120,
        )
        diagnostics = []
        checked = []
        for line in result.stdout.splitlines():
            path = Path(line.strip())
            if path.is_absolute() and path.suffix in (".ts", ".tsx", ".mts", ".cts", ".json"):
                if not path.resolve().is_relative_to(work):
                    raise FrontendCheckError(
                        "unlocked_dependency",
                        "Compiler resolved a file outside the verified workspace.",
                    )
                checked.append(path)
            else:
                diagnostics.append(line)
        if result.returncode:
            message = "\n".join(diagnostics) + result.stderr
            raise FrontendCheckError(
                "type_errors",
                message.replace(str(project), str(root / FRONTEND)).strip()
                or f"Native compiler exited with code {result.returncode}.",
            )
        if not any(p.is_relative_to(project / "src") for p in checked):
            raise FrontendCheckError(
                "missing_sources", "Compiler did not check any browser sources."
            )
        if source_digest(root) != before:
            raise FrontendCheckError(
                "source_changed", "Frontend sources changed during type checking."
            )
    return {
        "typescript": lock["typescript"]["version"],
        "platform": selected,
        "source_sha256": before,
        "files": len(checked),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print a machine-readable result.")
    args = parser.parse_args()
    try:
        result = check()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            json.dumps(
                {"ok": False, "code": getattr(exc, "code", "check_failed"), "error": str(exc)}
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    if args.json:
        print(json.dumps({"ok": True, **result}))
    else:
        print(f"TypeScript {result['typescript']}: {result['files']} files checked successfully.")


if __name__ == "__main__":
    main()
