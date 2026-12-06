"""Build a complete Windows x64 folder, ZIP and user-level NSIS installer."""

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.request
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def download(url: str, path: Path, expected: str | None = None):
    request = urllib.request.Request(url, headers={"User-Agent": "MAE-Agent-Windows-Build"})
    with urllib.request.urlopen(request, timeout=45) as response:
        data = response.read(32_000_001)
    if len(data) > 32_000_000:
        raise ValueError("Build-tool download exceeds limit")
    if expected and hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Build-tool checksum mismatch")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def prepare_runtime(inputs: Path):
    from copilot._cli_download import ensure_runtime_wrapper
    from copilot._cli_version import CLI_VERSION

    cache = ROOT / ".local/windows-build/runtime-cache" / CLI_VERSION
    os.environ["COPILOT_CLI_EXTRACT_DIR"] = str(cache)
    # The pinned SDK verifies the official GitHub release archive before extraction.
    wrapper = Path(ensure_runtime_wrapper())
    target = inputs / "copilot-runtime"
    shutil.copytree(wrapper.parent, target)
    manifest = {"version": CLI_VERSION, "files": {}}
    for file in sorted(target.rglob("*")):
        if file.is_file():
            with file.open("rb") as source:
                manifest["files"][file.relative_to(target).as_posix()] = hashlib.file_digest(
                    source, "sha256"
                ).hexdigest()
    (inputs / "runtime-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def collect_licenses(inputs: Path):
    from packaging.requirements import Requirement

    destination = inputs / "licenses"
    destination.mkdir()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    pending = [Requirement(item).name for item in project["dependencies"]]
    seen = set()
    inventory = []
    while pending:
        name = pending.pop()
        normalized = name.lower().replace("_", "-")
        if normalized in seen:
            continue
        seen.add(normalized)
        dist = importlib.metadata.distribution(name)
        inventory.append({"name": dist.metadata["Name"], "version": dist.version})
        for item in dist.files or []:
            if any(
                word in item.name.lower()
                for word in ("license", "licence", "copying", "notice", "authors")
            ):
                source = Path(dist.locate_file(item))
                if source.is_file():
                    target = destination / normalized / str(item).replace("..", "_")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
        for item in dist.requires or []:
            requirement = Requirement(item)
            if requirement.marker is None or requirement.marker.evaluate():
                pending.append(requirement.name)
    for source in (Path(sys.base_prefix) / "LICENSE.txt", Path(sys.base_prefix) / "LICENSE"):
        if source.is_file():
            shutil.copy2(source, destination / "Python-LICENSE.txt")
            break
    for name in ("GitHub-Copilot-CLI-LICENSE.md", "GitHub-Copilot-SDK-LICENSE.txt"):
        shutil.copy2(ROOT / "packaging/licenses" / name, destination / name)
    (destination / "components.json").write_text(json.dumps(inventory, indent=2), encoding="utf-8")
    return inventory


def make_icon():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (256, 256))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 255, 255), radius=55, fill="#122238")
    draw.line(
        [(64, 179), (64, 77), (128, 141), (192, 77), (192, 179)],
        fill="#82e6bc",
        width=23,
        joint="curve",
    )
    image.save(
        ROOT / "frontend/public/mae-agent.ico",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    image.close()


def nsis_compiler():
    lock_file = ROOT / "packaging/windows-build.lock.json"
    lock = json.loads(lock_file.read_text(encoding="utf-8"))["nsis"]
    tools = ROOT / ".local/windows-build/tools"
    archive = tools / f"nsis-{lock['version']}.zip"
    if not archive.is_file():
        download(lock["url"], archive, lock["sha256"])
    if hashlib.sha256(archive.read_bytes()).hexdigest() != lock["sha256"]:
        raise ValueError("Cached NSIS checksum mismatch")
    with zipfile.ZipFile(archive) as package:
        for item in package.infolist():
            if not (tools / item.filename).resolve().is_relative_to(tools.resolve()):
                raise ValueError("Invalid NSIS archive member")
        package.extractall(tools)
    return tools / f"nsis-{lock['version']}" / "makensis.exe"


def uninstall_manifest(package: Path, destination: Path):
    lines = []
    for file in sorted(package.rglob("*")):
        if file.is_file():
            name = str(file.relative_to(package))
            if any(char in name for char in ("$", '"', "\n", "\r")):
                raise ValueError("Unsupported installer filename")
            lines.append(f'!insertmacro DeleteOwnedFile "$INSTDIR\\{name}"')
    lines.append("!ifndef MAE_CHECK_NEW_FILES")
    for folder in sorted(
        (p for p in package.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True
    ):
        lines.append(f'RMDir "$INSTDIR\\{folder.relative_to(package)}"')
    lines.append("!endif")
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")


RELEASE_FILE = ROOT / "app/_release.py"


def release_version():
    """The release tag the package is built from, shown in the app and diagnostics."""
    explicit = os.environ.get("MAE_RELEASE_VERSION", "").strip()
    if explicit:
        version = explicit
    elif os.environ.get("GITHUB_REF_TYPE") == "tag" and os.environ.get("GITHUB_REF_NAME"):
        version = os.environ["GITHUB_REF_NAME"].strip()
    else:
        try:
            described = subprocess.run(
                ["git", "describe", "--tags", "--always", "--dirty"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            described = ""
        version = f"{described} lokal" if described else "lokaler Build"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+ -]{0,63}", version):
        raise ValueError(f"Unusable release version: {version!r}")
    return version


def installer_version(release, fallback):
    """Windows shows this under installed apps; only plain x.y.z versions qualify."""
    match = re.fullmatch(r"v?(\d+\.\d+\.\d+)", release)
    return match.group(1) if match else fallback


def build(output: Path, *, skip_frontend=False):
    if sys.platform != "win32" or platform.machine().lower() not in ("amd64", "x86_64"):
        raise ValueError("Build this Windows x64 package on Windows x64.")
    from app.adapters.inbound.desktop.frontend_assets import verify_bundle

    if output.exists():
        raise ValueError("The output directory already exists. Choose a new directory.")
    work = ROOT / ".local/windows-build" / uuid.uuid4().hex
    inputs = work / "input"
    inputs.mkdir(parents=True)
    print("Preparing pinned native runtime and licenses", flush=True)
    prepare_runtime(inputs)
    inventory = collect_licenses(inputs)
    make_icon()
    if not skip_frontend:
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/build_frontend.py")], cwd=ROOT, check=True
        )
    verify_bundle(ROOT)
    release = release_version()
    print(f"Release version {release}", flush=True)
    RELEASE_FILE.write_text(
        f'"""Written by scripts/build_windows.py; not versioned."""\n\nVERSION = {release!r}\n',
        encoding="utf-8",
    )
    try:
        _build_package(output, work, inputs, inventory, release)
    finally:
        RELEASE_FILE.unlink(missing_ok=True)


def _build_package(output, work, inputs, inventory, release):
    env = os.environ.copy()
    env["MAE_PACKAGE_INPUT"] = str(inputs)
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--log-level",
        "WARN",
        "--workpath",
        str(work / "build"),
        "--distpath",
        str(work / "dist"),
        str(ROOT / "packaging/MAE-Agent.spec"),
    ]
    print("Building standalone executable", flush=True)
    subprocess.run(command, cwd=ROOT, env=env, check=True)
    package = work / "dist/MAE-Agent"
    shutil.copy2(ROOT / "packaging/LIESMICH.txt", package / "LIESMICH.txt")
    for source, target in (
        ("docs/provider-probe.md", "PROVIDER-DIAGNOSE.md"),
        ("docs/job-diagnosis.md", "JOB-DIAGNOSE.md"),
        ("docs/validation-recovery-execution-pc.md", "DIAGNOSE-NAECHSTER-TEST.md"),
    ):
        source_path = ROOT / source
        if source_path.is_file():
            shutil.copy2(source_path, package / target)
    result = work / "self-test.json"
    clean_env = os.environ.copy()
    for key in tuple(clean_env):
        if key.startswith(("PYTHON", "COPILOT", "UV_", "MAE_", "MEA_")) or key in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
        ):
            clean_env.pop(key, None)
    clean_env["PATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32")
    clean_env["LOCALAPPDATA"] = str(work / "clean-profile")
    print("Testing bundled PDF, Excel, UI, Tcl and native Copilot files", flush=True)
    completed = subprocess.run(
        [str(package / "MAE-Agent.exe"), "--self-test", "--result", str(result)],
        cwd=work,
        env=clean_env,
        timeout=90,
        check=False,
    )
    report = (
        json.loads(result.read_text(encoding="utf-8"))
        if result.exists()
        else {"ok": False, "exit_code": completed.returncode}
    )
    if completed.returncode or not report.get("ok"):
        raise ValueError(f"Executable self-test failed: {report}; build directory: {work}")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    compiler = nsis_compiler()
    uninstall = work / "uninstall-files.nsh"
    uninstall_manifest(package, uninstall)
    installer = work / "MAE-Agent-Setup.exe"
    print("Building user installer", flush=True)
    subprocess.run(
        [
            str(compiler),
            "/V2",
            f"/DPACKAGE_DIR={package}",
            f"/DOUTPUT_FILE={installer}",
            f"/DAPP_VERSION={installer_version(release, version)}",
            f"/DAPP_ICON={ROOT / 'frontend/public/mae-agent.ico'}",
            f"/DUNINSTALL_FILES={uninstall}",
            str(ROOT / "packaging/installer.nsi"),
        ],
        cwd=ROOT,
        check=True,
    )
    output.mkdir(parents=True)
    shutil.copytree(package, output / "MAE-Agent")
    shutil.copy2(installer, output / installer.name)
    shutil.copy2(ROOT / "packaging/LIESMICH.txt", output / "LIESMICH.txt")
    for source, target in (
        ("docs/provider-probe.md", "PROVIDER-DIAGNOSE.md"),
        ("docs/job-diagnosis.md", "JOB-DIAGNOSE.md"),
        ("docs/validation-recovery-execution-pc.md", "DIAGNOSE-NAECHSTER-TEST.md"),
    ):
        source_path = ROOT / source
        if source_path.is_file():
            shutil.copy2(source_path, output / target)
    shutil.make_archive(
        str(output / "MAE-Agent-Portable"), "zip", root_dir=output, base_dir="MAE-Agent"
    )
    from app.infrastructure.diagnostics.diagnostic_runtime import application_build_identity

    receipt = {
        "version": version,
        "release": release,
        "platform": "win32-x64",
        "application_source": application_build_identity(),
        "executable_sha256": hashlib.sha256((package / "MAE-Agent.exe").read_bytes()).hexdigest(),
        "self_test": report,
        "components": inventory,
        "files": {
            file.name: hashlib.sha256(file.read_bytes()).hexdigest()
            for file in output.iterdir()
            if file.is_file()
        },
    }
    (output / "build-receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    print(f"Windows package ready: {output}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/MAE-Agent-Windows")
    parser.add_argument("--skip-frontend", action="store_true")
    options = parser.parse_args()
    build(options.output.resolve(), skip_frontend=options.skip_frontend)
