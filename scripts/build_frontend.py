"""Build the browser UI with Python and a pinned native esbuild executable.

No Node.js, npm, package lifecycle scripts, or globally installed tools are used.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import uuid
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verify_integrity(data: bytes, integrity: str) -> None:
    algorithm, encoded = integrity.split("-", 1)
    if algorithm != "sha512":
        raise ValueError("Only locked SHA-512 package integrity is supported.")
    expected = base64.b64decode(encoded, validate=True)
    if len(expected) != 64 or hashlib.sha512(data).digest() != expected:
        raise ValueError("Package integrity check failed; no package was executed.")


def registry_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "registry.npmjs.org"
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Package downloads must use the official HTTPS npm registry.")


class RegistryRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        registry_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def archive_for(package: dict, cache: Path) -> Path:
    registry_url(package["url"])
    key = hashlib.sha256(package["integrity"].encode("ascii")).hexdigest()
    archive = cache / f"{key}.tgz"
    if archive.is_file():
        data = archive.read_bytes()
        if len(data) > MAX_ARCHIVE:
            raise ValueError("Cached package exceeds the size limit.")
        verify_integrity(data, package["integrity"])
        return archive
    opener = urllib.request.build_opener(RegistryRedirect())
    with opener.open(package["url"], timeout=30) as response:
        registry_url(response.url)
        data = response.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE:
        raise ValueError("Downloaded package exceeds the size limit.")
    verify_integrity(data, package["integrity"])
    temporary = archive.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, archive)
    finally:
        temporary.unlink(missing_ok=True)
    return archive


def unpack(archive: Path, destination: Path, *, package_root: str = "package") -> None:
    """Only regular files/directories under a locked root; never extract tar links."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", package_root):
        raise ValueError("Invalid package archive root.")
    destination.mkdir(parents=True, exist_ok=True)
    base = destination.resolve()
    total = 0
    seen: set[str] = set()
    with tarfile.open(archive, "r:gz") as package:
        for index, member in enumerate(package):
            path = PurePosixPath(member.name)
            if (
                index > 100_000
                or not path.parts
                or path.parts[0] != package_root
                or any(part in ("..", ".") for part in path.parts)
                or "\\" in member.name
                or ":" in member.name
                or path.is_absolute()
                or not (member.isdir() or member.isfile())
            ):
                raise ValueError("Unsafe package archive entry.")
            relative = Path(*path.parts[1:])
            target = (destination / relative).resolve()
            if not target.is_relative_to(base):
                raise ValueError("Package entry leaves its extraction directory.")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            key = relative.as_posix().casefold()
            if key in seen:
                raise ValueError("Duplicate package archive file.")
            seen.add(key)
            total += member.size
            if member.size < 0 or total > MAX_EXPANDED:
                raise ValueError("Expanded package exceeds the size limit.")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = package.extractfile(member)
            if source is None:
                raise ValueError("Package file content is missing.")
            with source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)


def native_platform() -> str:
    machine = platform.machine().lower()
    architecture = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine
    )
    key = f"{sys.platform}-{architecture}"
    if key not in ("win32-x64", "linux-x64", "darwin-x64", "darwin-arm64"):
        raise ValueError(f"No pinned native esbuild package for {sys.platform}/{machine}.")
    return key


def validate_output(stage: Path, manifest: dict) -> None:
    actual = {
        p.relative_to(stage).as_posix(): sha256(p)
        for p in stage.rglob("*")
        if p.is_file() and p.name != "manifest.json"
    }
    if actual != manifest["files"]:
        raise ValueError("Browser output does not match its manifest.")
    html = (stage / "index.html").read_text(encoding="utf-8")
    if "/src/main.tsx" in html:
        raise ValueError("HTML still refers to the uncompiled source.")
    assets = re.findall(r'(?:src|href)=["\'](/assets/[^"\']+)["\']', html)
    if not any(p.endswith(".js") for p in assets) or not any(p.endswith(".css") for p in assets):
        raise ValueError("Browser HTML is missing its JavaScript or CSS bundle.")
    for path in assets:
        if path.lstrip("/") not in actual:
            raise ValueError("Browser HTML references a missing asset.")


def cleanup_build_directory(path: Path, parent: Path, prefix: str) -> None:
    """Only remove an owned build directory; cleanup never invalidates publication."""
    if (
        path.resolve().parent != parent.resolve()
        or not path.name.startswith(prefix)
        or path.is_symlink()
    ):
        raise ValueError("Build cleanup target is outside the expected workspace.")
    try:
        shutil.rmtree(path)
    except OSError as exc:
        print(
            f"Warning: build directory retained for later cleanup: {path} ({exc})", file=sys.stderr
        )


def publish(stage: Path, target: Path) -> None:
    """Swap only a validated build; restore the prior directory on failure."""
    parent = target.parent.resolve()
    if stage.resolve().parent != parent or target.resolve().parent != parent:
        raise ValueError("Publication requires sibling staging and output directories.")
    if target.is_symlink() or stage.is_symlink():
        raise ValueError("Publication does not follow directory links.")
    backup = parent / f".web-previous-{uuid.uuid4().hex}"
    existed = target.exists()
    if existed:
        os.replace(target, backup)
    try:
        os.replace(stage, target)
    except BaseException:
        if existed:
            os.replace(backup, target)
        raise
    if existed:
        cleanup_build_directory(backup, parent, ".web-previous-")


def build(root: Path = ROOT) -> Path:
    root = root.resolve()
    sys.path.insert(0, str(ROOT))
    from app.adapters.inbound.desktop.frontend_assets import FRONTEND, source_digest

    frontend = root / FRONTEND

    before = source_digest(root)
    lock = json.loads((root / "config/frontend-build.lock.json").read_text(encoding="utf-8"))
    if lock.get("schema_version") != 1:
        raise ValueError("Unsupported frontend build lock schema.")
    native = lock["esbuild"]["platforms"][native_platform()]
    cache = root / ".local/frontend-build"
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="work-", dir=cache) as work_name:
        work = Path(work_name)
        # Published browser assets inherit the repository's read permissions.
        # Windows Python's mkdtemp uses a private ACL intended for secret scratch data.
        stage = root / f".web-build-{uuid.uuid4().hex}"
        stage.mkdir()
        try:
            vendor = work / "vendor"
            packages: dict[str, Path] = {}
            for item in lock["packages"]:
                name = item["name"]
                if not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name in packages:
                    raise ValueError("Invalid or duplicate browser package name.")
                folder = vendor / name
                unpack(archive_for(item, cache), folder)
                metadata = json.loads((folder / "package.json").read_text(encoding="utf-8"))
                if metadata["name"] != name or metadata["version"] != item["version"]:
                    raise ValueError("Browser package version does not match the lock.")
                packages[name] = folder
            tool = work / "tool"
            unpack(archive_for(native, cache), tool)
            executable = (tool / native["executable"]).resolve()
            if not executable.is_relative_to(tool.resolve()) or not executable.is_file():
                raise ValueError("Native builder path is invalid.")
            environment = os.environ.copy()
            environment.pop("NODE_PATH", None)
            environment.pop("NODE_OPTIONS", None)
            version = subprocess.run(
                [str(executable), "--version"],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()
            if version != lock["esbuild"]["version"]:
                raise ValueError("Native builder version does not match the lock.")
            metafile = work / "outputs.json"
            command = [
                str(executable),
                "src/main.tsx",
                "--bundle",
                "--platform=browser",
                "--format=esm",
                "--jsx=automatic",
                "--target=es2022",
                "--minify",
                "--legal-comments=linked",
                "--entry-names=app-[hash]",
                f"--outdir={stage / 'assets'}",
                f"--metafile={metafile}",
                *[f"--alias:{name}={folder}" for name, folder in packages.items()],
            ]
            subprocess.run(command, cwd=frontend, check=True, env=environment)
            metadata = json.loads(metafile.read_text(encoding="utf-8"))
            entries = [
                (Path(name), info)
                for name, info in metadata["outputs"].items()
                if info.get("entryPoint", "").replace("\\", "/") == "src/main.tsx"
            ]
            if len(entries) != 1:
                raise ValueError("Expected exactly one browser JavaScript entrypoint.")
            script, info = entries[0]
            script = (frontend / script).resolve().relative_to(stage.resolve()).as_posix()
            css = (frontend / info["cssBundle"]).resolve().relative_to(stage.resolve()).as_posix()
            html = (frontend / "index.html").read_text(encoding="utf-8")
            html, count = re.subn(
                r'<script\b[^>]*\bsrc=["\']/src/main\.tsx["\'][^>]*>\s*</script>',
                f'<script type="module" src="/{script}"></script>',
                html,
            )
            if count != 1 or html.count("</head>") != 1:
                raise ValueError("Source HTML has an unexpected entrypoint structure.")
            html = html.replace(
                "</head>", f'    <link rel="stylesheet" href="/{css}" />\n  </head>'
            )
            (stage / "index.html").write_text(html, encoding="utf-8", newline="\n")
            for source in (frontend / "public").rglob("*"):
                if source.is_symlink():
                    raise ValueError("Public assets must not be symbolic links.")
                if source.is_file():
                    destination = stage / source.relative_to(frontend / "public")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
            licenses = stage / "licenses"
            licenses.mkdir()
            for name, folder in packages.items():
                license_file = folder / "LICENSE"
                if not license_file.is_file():
                    raise ValueError(f"Missing license for {name}.")
                shutil.copyfile(license_file, licenses / f"{name}.txt")
            manifest = {
                "schema_version": 1,
                "source_sha256": before,
                "files": {
                    p.relative_to(stage).as_posix(): sha256(p)
                    for p in sorted(stage.rglob("*"))
                    if p.is_file()
                },
                "build": {"esbuild": version},
            }
            (stage / "manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            validate_output(stage, manifest)
            if source_digest(root) != before:
                raise ValueError("Source files changed during compilation; prior build preserved.")
            publish(stage, root / "web")
        finally:
            if stage.exists():
                cleanup_build_directory(stage, root, ".web-build-")
    return root / "web"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(f"Browser assets ready: {build()}")


if __name__ == "__main__":
    main()
