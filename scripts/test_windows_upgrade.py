"""Exercise the production NSIS upgrade logic using tiny, offline Windows fixtures.

No MAE model, runtime, documents or credentials are needed. The test refuses to
start if a real MAE installation or its shortcuts already exist for this user.
It temporarily uses only MAE's two HKCU registration keys and known shortcuts.
All installer payloads and installation directories are inside a unique,
verified .local/windows-upgrade-tests directory.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import shutil
import subprocess
import sys
import time
import winreg
from pathlib import Path
from uuid import uuid4

from build_windows import uninstall_manifest

ROOT = Path(__file__).resolve().parents[1]
TEST_ROOT = ROOT / ".local/windows-upgrade-tests"
APP_KEY = r"Software\MAE-Agent"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent"
MUTEX = r"Local\MAE-Agent-Desktop"


def folder_path(identifier: int) -> Path:
    value = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, identifier, None, 0, value) != 0:
        raise RuntimeError("The Windows user directory could not be resolved")
    return Path(value.value)


def registry_exists(name: str) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, name):
            return True
    except FileNotFoundError:
        return False


def installed_path() -> Path | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APP_KEY) as key:
            return Path(winreg.QueryValueEx(key, "InstallDir")[0]).resolve()
    except FileNotFoundError:
        return None


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class UpgradeTest:
    def __init__(self, makensis: Path, legacy_ref: str):
        self.makensis = makensis.resolve()
        self.legacy_ref = legacy_ref
        self.work = (TEST_ROOT / uuid4().hex).resolve()
        self.desktop_link = folder_path(0x10) / "MAE Agent.lnk"
        self.start_menu = folder_path(0x02) / "MAE Agent"
        self.checks: dict[str, bool] = {}
        self.commands: list[dict] = []
        self.current: Path | None = None
        self.preflight_guard()
        self.work.mkdir(parents=True)

    def preflight_guard(self):
        if (
            registry_exists(APP_KEY)
            or registry_exists(UNINSTALL_KEY)
            or self.desktop_link.exists()
            or self.start_menu.exists()
        ):
            raise RuntimeError("A real installation or MAE shortcut exists; test aborted untouched")
        if not self.work.is_relative_to(TEST_ROOT.resolve()):
            raise RuntimeError("The test directory escaped its intended workspace")
        if not self.makensis.is_file():
            raise FileNotFoundError(self.makensis)

    def run(self, command: list[str] | str, *, label: str, timeout: int = 45) -> int:
        started = time.monotonic()
        result = subprocess.run(
            command,
            cwd=self.work,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.commands.append(
            {
                "label": label,
                "exit_code": result.returncode,
                "seconds": round(time.monotonic() - started, 3),
            }
        )
        if label.startswith("compile") and result.returncode:
            raise RuntimeError(result.stdout.decode("utf-8", errors="replace")[-12000:])
        return result.returncode

    def compile(self, script: Path, definitions: dict[str, str], label: str):
        return self.run(
            [
                str(self.makensis),
                "/V2",
                *[f"/D{name}={value}" for name, value in definitions.items()],
                str(script),
            ],
            label=f"compile {label}",
        )

    def fixture(self, name: str, *, legacy: bool = False, self_test: str = "ok") -> Path:
        directory = self.work / "fixtures" / name
        payload = directory / "payload"
        payload.mkdir(parents=True)
        app_source = directory / "app.nsi"
        # The fixture performs only the supported --self-test/--result contract.
        # Its output contains neither host information nor user content.
        app_source.write_text(
            "\n".join(
                [
                    "Unicode True",
                    '!include "FileFunc.nsh"',
                    'Name "MAE installer test fixture"',
                    'OutFile "${APP_OUTPUT}"',
                    "RequestExecutionLevel user",
                    "SilentInstall silent",
                    'Section "Fixture"',
                    "  ${GetParameters} $0",
                    '  ${GetOptions} $0 "--result " $1',
                    '  StrCmp $1 "" invalid_result',
                    *(
                        ["  SetErrorLevel 7", "  Quit"]
                        if self_test == "fail"
                        else (
                            ["  SetErrorLevel 0", "  Quit"]
                            if self_test == "missing_result"
                            else [
                                '  FileOpen $2 "$1" w',
                                "  IfErrors invalid_result",
                                '  FileWrite $2 \'{"ok":true,"fixture":true}\'',
                                "  FileClose $2",
                                "  SetErrorLevel 0",
                                "  Quit",
                            ]
                        )
                    ),
                    "invalid_result:",
                    "  SetErrorLevel 8",
                    "SectionEnd",
                ]
            ),
            encoding="utf-8",
        )
        self.compile(app_source, {"APP_OUTPUT": str(payload / "MAE-Agent.exe")}, f"{name} app")
        (payload / "version.txt").write_text(name, encoding="utf-8")
        (payload / "_internal/licenses").mkdir(parents=True)
        (payload / "_internal/common.txt").write_text(name, encoding="utf-8")
        if legacy:
            (payload / "_internal/obsolete-legacy-only.txt").write_text(
                "old installed file", encoding="utf-8"
            )
        else:
            (payload / "introduced-new-only.txt").write_text("new installed file", encoding="utf-8")
        uninstall = directory / "uninstall-files.nsh"
        uninstall_manifest(payload, uninstall)
        if legacy:
            # The real shipped installer predates the stricter deletion macro.
            uninstall.write_text(
                uninstall.read_text(encoding="utf-8").replace(
                    "!insertmacro DeleteOwnedFile ", "Delete "
                ),
                encoding="utf-8",
            )
        installer_script = ROOT / "packaging/installer.nsi"
        if legacy:
            result = subprocess.run(
                ["git", "show", f"{self.legacy_ref}:packaging/installer.nsi"],
                cwd=ROOT,
                capture_output=True,
                timeout=15,
                check=True,
            )
            installer_script = directory / "legacy-installer.nsi"
            installer_script.write_bytes(result.stdout)
        installer = directory / "Setup.exe"
        self.compile(
            installer_script,
            {
                "PACKAGE_DIR": str(payload),
                "OUTPUT_FILE": str(installer),
                "APP_VERSION": "0.0.0-upgrade-test",
                "APP_ICON": str(ROOT / "public/mae-agent.ico"),
                "UNINSTALL_FILES": str(uninstall),
            },
            f"{name} installer",
        )
        return installer

    def install(self, installer: Path, target: Path, *, success: bool, label: str):
        target = target.resolve()
        # /D= must be the final, unquoted NSIS command-line tail; never use a shell.
        command = subprocess.list2cmdline([str(installer), "/S"]) + f" /D={target}"
        code = self.run(command, label=label)
        if success:
            assert code == 0, f"{label}: expected success, got {code}"
            assert (target / "MAE-Agent.exe").is_file(), label
            assert (target / "Uninstall.exe").is_file(), label
            assert installed_path() == target, label
            assert registry_exists(UNINSTALL_KEY), label
            assert self.desktop_link.is_file(), label
            assert (self.start_menu / "MAE Agent.lnk").is_file(), label
            self.current = target
        else:
            assert code != 0, f"{label}: rejected installation must return failure"

    def sentinels(self, installation: Path) -> dict[Path, str]:
        values = {
            "unrelated-document.txt": "An unrelated local document, not an installed program file.",
            "data/project.json": '{"user_owned_project":true}',
            "settings/custom-settings.json": '{"local_user_setting":true}',
            "settings/credentials.user": "synthetic-secret-sentinel-never-real-credentials",
        }
        result = {}
        for relative, value in values.items():
            path = installation / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8")
            result[path] = digest(path)
        return result

    def unchanged(self, snapshots: dict[Path, str]):
        assert all(path.is_file() and digest(path) == before for path, before in snapshots.items())

    def old_snapshot(self, installation: Path) -> dict[Path, str]:
        return {path: digest(path) for path in installation.rglob("*") if path.is_file()}

    def uninstall(self, installation: Path):
        assert installation.resolve().is_relative_to(self.work), (
            "Uninstall outside owned test directory"
        )
        if installed_path() not in (None, installation.resolve()):
            raise RuntimeError("Another installation appeared during the test; refusing cleanup")
        source = installation / "Uninstall.exe"
        copy = self.work / f"uninstall-{uuid4().hex}.exe"
        shutil.copy2(source, copy)
        # A copied uninstaller with _?= runs synchronously and can delete its original.
        command = subprocess.list2cmdline([str(copy), "/S"]) + f" _?={installation}"
        assert self.run(command, label="uninstall fixture") == 0
        assert not (installation / "MAE-Agent.exe").exists()
        assert not registry_exists(APP_KEY)
        assert not registry_exists(UNINSTALL_KEY)
        assert not self.desktop_link.exists()
        assert not self.start_menu.exists()
        self.current = None

    def legacy_install(self, name: str) -> tuple[Path, dict[Path, str]]:
        target = self.work / name / "Installed App"
        self.install(self.legacy, target, success=True, label=f"{name}: legacy install")
        return target, self.sentinels(target)

    def verify(self):
        self.legacy = self.fixture("legacy", legacy=True)
        self.updated = self.fixture("updated")
        self.broken = self.fixture("broken", self_test="fail")
        self.no_result = self.fixture("no-result", self_test="missing_result")

        old, user_files = self.legacy_install("same-path")
        self.install(self.updated, old, success=True, label="same-path upgrade")
        assert (old / "version.txt").read_text() == "updated"
        assert not (old / "_internal/obsolete-legacy-only.txt").exists()
        self.unchanged(user_files)
        self.uninstall(old)
        self.unchanged(user_files)
        self.checks["same_path_removes_obsolete_program_files_preserves_user_files"] = True
        self.checks["uninstall_preserves_unknown_documents_settings_and_credentials"] = True

        old, user_files = self.legacy_install("changed-path")
        new = self.work / "changed-path" / "New Installed App"
        self.install(self.updated, new, success=True, label="changed-path upgrade")
        assert not (old / "MAE-Agent.exe").exists()
        assert not (old / "_internal/obsolete-legacy-only.txt").exists()
        self.unchanged(user_files)
        assert (new / "version.txt").read_text() == "updated"
        self.uninstall(new)
        self.unchanged(user_files)
        self.checks["changed_install_directory_cleans_registered_old_application"] = True

        for name, installer in (
            ("self-test-failure", self.broken),
            ("self-test-missing-result", self.no_result),
        ):
            old, _ = self.legacy_install(name)
            snapshot = self.old_snapshot(old)
            self.install(installer, old, success=False, label=name)
            self.unchanged(snapshot)
            assert installed_path() == old
            self.uninstall(old)
            self.checks[f"{name}_preserves_complete_old_installation"] = True

        old, _ = self.legacy_install("missing-uninstaller")
        source, saved = old / "Uninstall.exe", old / "Uninstall.saved"
        source.rename(saved)
        try:
            snapshot = self.old_snapshot(old)
            self.install(self.updated, old, success=False, label="missing uninstaller")
            self.unchanged(snapshot)
            assert installed_path() == old
        finally:
            saved.rename(source)
        self.uninstall(old)
        self.checks["missing_uninstaller_preserves_old_installation"] = True

        old, _ = self.legacy_install("locked-obsolete-file")
        snapshot = self.old_snapshot(old)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.CreateFileW(
            str(old / "_internal/obsolete-legacy-only.txt"), 0x80000000, 3, None, 3, 0x80, None
        )
        assert handle and handle != ctypes.c_void_p(-1).value, (
            "Could not create the locked-file fixture"
        )
        try:
            self.install(self.updated, old, success=False, label="locked legacy-only file")
            self.unchanged(snapshot)
            assert installed_path() == old
        finally:
            kernel.CloseHandle(handle)
        self.uninstall(old)
        self.checks["locked_legacy_only_file_blocks_upgrade_before_uninstall"] = True

        old, _ = self.legacy_install("readonly-obsolete-file")
        snapshot = self.old_snapshot(old)
        readonly = old / "_internal/obsolete-legacy-only.txt"
        kernel.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        kernel.GetFileAttributesW.restype = ctypes.c_uint32
        kernel.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        attributes = kernel.GetFileAttributesW(str(readonly))
        assert attributes != 0xFFFFFFFF
        assert kernel.SetFileAttributesW(str(readonly), attributes | 1)
        try:
            self.install(self.updated, old, success=False, label="readonly legacy-only file")
            self.unchanged(snapshot)
            assert installed_path() == old
        finally:
            assert kernel.SetFileAttributesW(str(readonly), attributes)
        self.uninstall(old)
        self.checks["readonly_legacy_only_file_blocks_upgrade_before_uninstall"] = True

        old, _ = self.legacy_install("running-application")
        snapshot = self.old_snapshot(old)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel.CreateMutexW(None, False, MUTEX)
        assert handle and ctypes.get_last_error() != 183, "A real MAE instance may be running"
        try:
            self.install(self.updated, old, success=False, label="running application mutex")
            self.unchanged(snapshot)
            assert installed_path() == old
        finally:
            kernel.CloseHandle(handle)
        self.uninstall(old)
        self.checks["running_application_blocks_upgrade"] = True

        target = self.work / "unregistered nonempty destination"
        target.mkdir()
        user_files = self.sentinels(target)
        self.install(self.updated, target, success=False, label="unregistered nonempty destination")
        self.unchanged(user_files)
        assert not (target / "MAE-Agent.exe").exists()
        assert not registry_exists(APP_KEY)
        assert not registry_exists(UNINSTALL_KEY)
        self.checks["unregistered_nonempty_destination_is_not_overwritten"] = True

        old, user_files = self.legacy_install("new-payload-name-collision")
        collision = old / "introduced-new-only.txt"
        collision.write_text("This user-created file must never be overwritten", encoding="utf-8")
        user_files[collision] = digest(collision)
        self.install(
            self.updated, old, success=False, label="user file collides with new payload name"
        )
        self.unchanged(user_files)
        assert not (old / "MAE-Agent.exe").exists()
        assert not registry_exists(APP_KEY)
        assert not registry_exists(UNINSTALL_KEY)
        self.current = None
        self.checks["new_payload_name_collision_preserves_user_file_and_rejects_copy"] = True

        # Do not create or read user profile data. These nonexistent child paths
        # must be rejected before any output directory or registry key is created.
        for profile in ("MAE-Agent", "MEA-Agent"):
            target = folder_path(0x1C) / profile / f"upgrade-test-never-created-{self.work.name}"
            assert not target.exists()
            self.install(self.updated, target, success=False, label=f"protected {profile} profile")
            assert not target.exists(), "Installer wrote into a protected data profile"
            assert not registry_exists(APP_KEY)
            assert not registry_exists(UNINSTALL_KEY)
        self.checks["default_and_legacy_profile_descendants_are_rejected_without_writing"] = True

        target = self.work / "fresh installation"
        self.install(self.updated, target, success=True, label="fresh validated installation")
        user_files = self.sentinels(target)
        self.uninstall(target)
        self.unchanged(user_files)
        self.checks["fresh_installation_and_uninstall_succeed"] = True
        self.preflight_guard()

    def cleanup_installation(self):
        """Undo only this run's registered fixture, retaining evidence on disk."""
        target = installed_path()
        if target is not None:
            if not target.is_relative_to(self.work):
                raise RuntimeError("Registered path is not owned by this test; cleanup refused")
            if (target / "Uninstall.exe").is_file():
                self.uninstall(target)
            else:
                raise RuntimeError(f"Test fixture requires manual cleanup: {target}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--makensis", type=Path, default=ROOT / ".local/windows-build/tools/nsis-3.12/makensis.exe"
    )
    parser.add_argument(
        "--legacy-ref",
        default="108a9ba",
        help="Git commit containing the shipped pre-upgrade installer",
    )
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Run the NSIS integration tests on Windows")
    test = UpgradeTest(args.makensis, args.legacy_ref)
    error = None
    try:
        test.verify()
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            test.cleanup_installation()
        except BaseException as cleanup_error:
            error = f"{error or 'Verification completed'}; cleanup {type(cleanup_error).__name__}: {cleanup_error}"
            raise
        finally:
            report = {
                "ok": error is None,
                "checks": test.checks,
                "error": error,
                "work_directory": str(test.work),
                "legacy_ref": test.legacy_ref,
                "installer_source_sha256": digest(ROOT / "packaging/installer.nsi"),
                "commands": test.commands,
                "paid_provider_calls": 0,
            }
            args.report.resolve().parent.mkdir(parents=True, exist_ok=True)
            args.report.resolve().write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps(report), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
