# Executed by PyInstaller on Windows with the locked project build environment.
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

root = Path(SPECPATH).parent
inputs = Path(os.environ["MAE_PACKAGE_INPUT"])
data = [
    (str(root / "web"), "web"),
    (str(root / "resources" / "standard-matrix.json"), "resources"),
    (str(root / "resources" / "dedicated-profiles.json"), "resources"),
    (str(root / "resources" / "evaluation-template"), "resources/evaluation-template"),
    (str(inputs / "copilot-runtime"), "copilot-runtime"),
    (str(inputs / "runtime-manifest.json"), "."),
    (str(inputs / "licenses"), "licenses"),
]
binaries = []
hidden = collect_submodules("uvicorn")
# Written by scripts/build_windows.py from the release tag; imported lazily.
if (root / "app" / "_release.py").is_file():
    hidden.append("app._release")
for package in ("copilot", "pypdfium2", "pypdfium2_raw", "reportlab"):
    package_data, package_binaries, package_hidden = collect_all(package)
    data += package_data
    binaries += package_binaries
    hidden += package_hidden
for name in ("github-copilot-sdk", "fastapi", "pypdfium2", "reportlab"):
    data += copy_metadata(name, recursive=True)

a = Analysis(
    [str(root / "packaging" / "desktop_entry.py")], pathex=[str(root)], binaries=binaries,
    datas=data, hiddenimports=hidden, hookspath=[], runtime_hooks=[],
    excludes=["pytest", "ruff", "pip", "setuptools"], noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="MAE-Agent", debug=False,
    strip=False, upx=False, console=False, disable_windowed_traceback=True,
    icon=str(root / "frontend" / "public" / "mae-agent.ico"),
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="MAE-Agent")
