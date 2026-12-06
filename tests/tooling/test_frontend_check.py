import json
import subprocess
from pathlib import Path

import pytest

from scripts import check_frontend as checker


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("win32", "AMD64", "win32-x64"),
        ("win32", "ARM64", "win32-arm64"),
        ("linux", "x86_64", "linux-x64"),
        ("linux", "aarch64", "linux-arm64"),
        ("darwin", "x86_64", "darwin-x64"),
        ("darwin", "arm64", "darwin-arm64"),
    ],
)
def test_native_platforms(monkeypatch, system, machine, expected):
    monkeypatch.setattr(checker.sys, "platform", system)
    monkeypatch.setattr(checker.platform, "machine", lambda: machine)
    assert checker.native_platform() == expected


def test_unsupported_platform_fails_without_fallback(monkeypatch):
    monkeypatch.setattr(checker.platform, "machine", lambda: "unknown-cpu")
    with pytest.raises(checker.FrontendCheckError) as error:
        checker.native_platform()
    assert error.value.code == "unsupported_platform"


@pytest.fixture
def check_project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / "frontend/src").mkdir(parents=True)
    (root / "frontend/src/main.tsx").write_text("const value: string = 'ok';", encoding="utf-8")
    (root / "frontend/src/example.test.ts").write_text("import 'node:test';", encoding="utf-8")
    (root / "frontend/tsconfig.json").write_text('{"include":["src"]}', encoding="utf-8")
    (root / "config").mkdir()
    lock = {
        "schema_version": 1,
        "packages": [],
        "typescript": {
            "version": "7.0.2",
            "platforms": {"win32-x64": {"executable": "lib/tsc.exe"}},
        },
    }
    (root / "config/frontend-check.lock.json").write_text(json.dumps(lock), encoding="utf-8")
    monkeypatch.setattr(checker, "native_platform", lambda: "win32-x64")

    def install(_item, destination, _cache):
        (destination / "lib").mkdir(parents=True)
        (destination / "lib/tsc.exe").write_bytes(b"synthetic native executable")

    monkeypatch.setattr(checker, "install_package", install)
    return root


def compiler_stub(monkeypatch, root, *, external=False, fail=False):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert Path(command[0]).name == "tsc.exe"
        assert "NODE_PATH" not in kwargs["env"]
        assert "NODE_OPTIONS" not in kwargs["env"]
        if command[1] == "--version":
            return subprocess.CompletedProcess(command, 0, "Version 7.0.2\n")
        assert kwargs["check"] is False
        source = Path(command[2]).parent / "src/main.tsx"
        assert source.read_text(encoding="utf-8") == "const value: string = 'ok';"
        assert not (source.parent / "example.test.ts").exists()
        if external:
            source = root / "node_modules/unlocked/index.d.ts"
        diagnostics = "src/main.tsx(1,1): error TS2322: Type mismatch.\n" if fail else ""
        return subprocess.CompletedProcess(command, int(fail), diagnostics + str(source) + "\n", "")

    monkeypatch.setenv("NODE_PATH", "untrusted modules")
    monkeypatch.setenv("NODE_OPTIONS", "untrusted options")
    monkeypatch.setattr(checker.subprocess, "run", run)
    return calls


def test_check_uses_isolated_sources_and_native_executable(check_project, monkeypatch):
    calls = compiler_stub(monkeypatch, check_project)
    result = checker.check(check_project)
    assert result["typescript"] == "7.0.2"
    assert result["files"] == 1
    assert len(calls) == 2
    assert not list((check_project / ".local/frontend-build").glob("check-*"))


def test_dependency_resolved_outside_verified_workspace_is_rejected(check_project, monkeypatch):
    compiler_stub(monkeypatch, check_project, external=True)
    with pytest.raises(checker.FrontendCheckError) as error:
        checker.check(check_project)
    assert error.value.code == "unlocked_dependency"


def test_type_error_never_reports_success(check_project, monkeypatch):
    compiler_stub(monkeypatch, check_project, fail=True)
    with pytest.raises(checker.FrontendCheckError) as error:
        checker.check(check_project)
    assert error.value.code == "type_errors"
    assert "TS2322" in str(error.value)


def test_package_metadata_must_match_verified_lock(tmp_path, monkeypatch):
    def unpack(_archive, destination, **_kwargs):
        destination.mkdir()
        (destination / "package.json").write_text(
            '{"name":"@types/react", "version":"0.0.0"}', encoding="utf-8"
        )

    monkeypatch.setattr(checker, "unpack", unpack)
    monkeypatch.setattr(checker, "archive_for", lambda *_args: tmp_path / "verified.tgz")
    with pytest.raises(checker.FrontendCheckError) as error:
        checker.install_package(
            {"name": "@types/react", "version": "19.3.0"}, tmp_path / "package", tmp_path
        )
    assert error.value.code == "package_mismatch"
