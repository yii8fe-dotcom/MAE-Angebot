# Executed by PyInstaller on Windows with the locked project build environment.
import os
import json
import zipfile
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

root = Path(SPECPATH).parent
inputs = Path(os.environ["MAE_PACKAGE_INPUT"])
data = [
    (str(root / "web"), "web"),
    (str(root / "public"), "public"),
    (str(root / "config" / "standard-matrix.json"), "config"),
    (str(root / "config" / "evaluation-template"), "config/evaluation-template"),
    (str(inputs / "copilot-runtime"), "copilot-runtime"),
    (str(inputs / "runtime-manifest.json"), "."),
    (str(inputs / "licenses"), "licenses"),
]
saved_run = root / "saved-runs" / "adler-2026-09-22"
saved_manifest = saved_run / "MANIFEST.json"
saved_archive = saved_run / "run-archive.zip"
try:
    manifest = json.loads(saved_manifest.read_text(encoding="utf-8"))
    with zipfile.ZipFile(saved_archive) as archive:
        has_project = "run-01/final/project.json" in archive.namelist()
    if manifest.get("archive") == saved_archive.name and has_project:
        data.extend(
            [
                (str(saved_manifest), "saved-runs/adler-2026-09-22"),
                (str(saved_archive), "saved-runs/adler-2026-09-22"),
            ]
        )
except (OSError, ValueError, KeyError, zipfile.BadZipFile):
    pass
binaries = []
hidden = collect_submodules("uvicorn")
# Written by scripts/build_windows.py from the release tag; imported lazily.
if (root / "app" / "_release.py").is_file():
    hidden.append("app._release")
for package in ("copilot", "pypdfium2", "pypdfium2_raw"):
    package_data, package_binaries, package_hidden = collect_all(package)
    data += package_data
    binaries += package_binaries
    hidden += package_hidden
for name in ("github-copilot-sdk", "fastapi", "pypdfium2"):
    data += copy_metadata(name, recursive=True)

a = Analysis(
    [str(root / "desktop_entry.py")], pathex=[str(root)], binaries=binaries,
    datas=data, hiddenimports=hidden, hookspath=[], runtime_hooks=[],
    excludes=["pytest", "ruff", "pip", "setuptools"], noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="MAE-Agent", debug=False,
    strip=False, upx=False, console=False, disable_windowed_traceback=True,
    icon=str(root / "public" / "mae-agent.ico"),
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="MAE-Agent")
