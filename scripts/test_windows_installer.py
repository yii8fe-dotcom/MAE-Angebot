"""Install and uninstall the exact installer in an isolated project directory."""

import argparse
import ctypes
import json
import os
import subprocess
import time
import winreg
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent"


def registry_exists(name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, name):
            return True
    except FileNotFoundError:
        return False


def verify(installer: Path, report: Path, previous_installer: Path | None = None):
    desktop_buffer = ctypes.create_unicode_buffer(32768)
    result = ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, desktop_buffer)
    if result != 0:
        raise ValueError("Desktop directory could not be resolved")
    desktop_link = Path(desktop_buffer.value) / "MAE Agent.lnk"
    start_menu = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/MAE Agent"
    if (
        registry_exists(REGISTRY)
        or registry_exists(r"Software\MAE-Agent")
        or desktop_link.exists()
        or start_menu.exists()
    ):
        raise ValueError("An existing installation or shortcut would be changed; test aborted.")
    work = ROOT / ".local/windows-installer-tests" / uuid4().hex
    installation = work / "Installed App"
    installation = installation.resolve()
    if not installation.is_relative_to((ROOT / ".local/windows-installer-tests").resolve()):
        raise ValueError("Installer test directory escaped the workspace")
    work.mkdir(parents=True)
    # NSIS requires /D= as the final, unquoted command-line tail. No shell is used.
    first_installer = previous_installer or installer
    command = subprocess.list2cmdline([str(first_installer), "/S"]) + f" /D={installation}"
    subprocess.run(command, cwd=work, timeout=120, check=True)
    executable = installation / "MAE-Agent.exe"
    assert executable.is_file()
    sentinel = installation / "user-created-file.txt"
    sentinel.write_text(
        "This file was not installed and must survive upgrade and uninstallation.", encoding="utf-8"
    )
    if previous_installer:
        command = subprocess.list2cmdline([str(installer), "/S"]) + f" /D={installation}"
        subprocess.run(command, cwd=work, timeout=120, check=True)
        assert executable.is_file()
        assert sentinel.read_text(encoding="utf-8").startswith("This file was not installed")
    assert desktop_link.is_file()
    assert (start_menu / "MAE Agent.lnk").is_file()
    assert registry_exists(REGISTRY)
    assert (installation / "_internal/licenses/NSIS-LICENSE.txt").is_file()
    result_file = work / "installed-self-test.json"
    subprocess.run(
        [str(executable), "--self-test", "--result", str(result_file)],
        cwd=work,
        timeout=90,
        check=True,
    )
    assert json.loads(result_file.read_text())["ok"]
    subprocess.run([str(installation / "Uninstall.exe"), "/S"], cwd=work, timeout=60, check=True)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if (
            not executable.exists()
            and not registry_exists(REGISTRY)
            and not desktop_link.exists()
            and not start_menu.exists()
        ):
            break
        time.sleep(0.2)
    else:
        raise AssertionError("Uninstaller did not remove the installed application and shortcuts")
    assert sentinel.read_text(encoding="utf-8").startswith("This file was not installed")
    assert not registry_exists(r"Software\MAE-Agent")
    checks = {
        "install_in_path_with_spaces": True,
        "start_menu_and_desktop_shortcuts": True,
        "installed_executable_self_test": True,
        "uninstall": True,
        "unrelated_file_preserved": True,
        "temporary_registry_entries_removed": True,
    }
    if previous_installer:
        checks["upgrade_previous_full_package_preserves_unrelated_file"] = True
    report.write_text(json.dumps({"ok": True, "checks": checks}, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "checks": checks}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installer", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--previous-installer", type=Path)
    args = parser.parse_args()
    verify(
        args.installer.resolve(),
        args.report.resolve(),
        args.previous_installer.resolve() if args.previous_installer else None,
    )
