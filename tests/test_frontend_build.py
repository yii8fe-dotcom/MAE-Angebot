import base64
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from scripts import build_frontend as builder


def archive(path: Path, entries: list[tuple[str, bytes, bytes]]) -> Path:
    with tarfile.open(path, "w:gz") as output:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            info.linkname = "../../outside"
            output.addfile(info, io.BytesIO(data) if info.size else None)
    return path


def test_package_integrity_rejects_changed_bytes():
    data = b"verified package"
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    builder.verify_integrity(data, integrity)
    with pytest.raises(ValueError, match="integrity"):
        builder.verify_integrity(data + b"modified", integrity)


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("package/../../outside", tarfile.REGTYPE),
        ("/outside", tarfile.REGTYPE),
        ("package/link", tarfile.SYMTYPE),
        ("package/hard", tarfile.LNKTYPE),
        ("package/C:outside", tarfile.REGTYPE),
        ("package\\outside", tarfile.REGTYPE),
    ],
)
def test_package_extraction_rejects_escaping_paths_and_links(tmp_path, name, kind):
    source = archive(tmp_path / "unsafe.tgz", [(name, b"bad", kind)])
    with pytest.raises(ValueError, match="Unsafe"):
        builder.unpack(source, tmp_path / "vendor")
    assert not (tmp_path / "outside").exists()


def test_package_extraction_preserves_browser_source(tmp_path):
    source = archive(
        tmp_path / "valid.tgz",
        [("package/dist/browser.js", b"export const works = true;", tarfile.REGTYPE)],
    )
    builder.unpack(source, tmp_path / "vendor")
    assert (tmp_path / "vendor/dist/browser.js").read_bytes() == b"export const works = true;"


def test_type_package_uses_explicit_safe_archive_root(tmp_path):
    source = archive(
        tmp_path / "types.tgz",
        [("react/index.d.ts", b"export type Node = string;", tarfile.REGTYPE)],
    )
    builder.unpack(source, tmp_path / "types", package_root="react")
    assert (tmp_path / "types/index.d.ts").read_bytes() == b"export type Node = string;"
    with pytest.raises(ValueError, match="archive root"):
        builder.unpack(source, tmp_path / "escape", package_root="../react")


def test_untrusted_cached_package_never_triggers_download_or_execution(tmp_path, monkeypatch):
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(b"expected").digest()).decode()
    key = hashlib.sha256(integrity.encode("ascii")).hexdigest()
    (tmp_path / f"{key}.tgz").write_bytes(b"tampered")
    monkeypatch.setattr(
        builder.urllib.request,
        "build_opener",
        lambda *args: pytest.fail("Corrupt cache must be rejected before downloading."),
    )
    with pytest.raises(ValueError, match="integrity"):
        builder.archive_for(
            {"url": "https://registry.npmjs.org/react/-/react-19.3.0.tgz", "integrity": integrity},
            tmp_path,
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://registry.npmjs.org/pkg",
        "https://example.com/pkg",
        "https://user@registry.npmjs.org/pkg",
    ],
)
def test_package_downloads_require_official_https_registry(url):
    with pytest.raises(ValueError, match="official HTTPS"):
        builder.registry_url(url)


def test_failed_publication_restores_complete_previous_bundle(tmp_path, monkeypatch):
    target = tmp_path / "web"
    stage = tmp_path / ".web-build-test"
    target.mkdir()
    stage.mkdir()
    (target / "index.html").write_text("old working UI")
    (stage / "index.html").write_text("new UI")
    replace = builder.os.replace

    def fail_final(source, destination):
        if source == stage:
            raise OSError("simulated publication failure")
        return replace(source, destination)

    monkeypatch.setattr(builder.os, "replace", fail_final)
    with pytest.raises(OSError, match="simulated"):
        builder.publish(stage, target)
    assert (target / "index.html").read_text() == "old working UI"
    assert not list(tmp_path.glob(".web-previous-*"))


def test_validation_rejects_missing_or_changed_browser_assets(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        '<script src="/assets/app.js"></script><link href="/assets/app.css">'
    )
    (tmp_path / "assets/app.js").write_text("window.ui = true")
    (tmp_path / "assets/app.css").write_text("body { color: black }")
    manifest = {
        "files": {
            p.relative_to(tmp_path).as_posix(): builder.sha256(p)
            for p in tmp_path.rglob("*")
            if p.is_file()
        }
    }
    builder.validate_output(tmp_path, manifest)
    (tmp_path / "assets/app.js").write_text("changed")
    with pytest.raises(ValueError, match="manifest"):
        builder.validate_output(tmp_path, manifest)


def test_successful_publication_retains_backup_if_cleanup_is_denied(tmp_path, monkeypatch, capsys):
    target = tmp_path / "web"
    stage = tmp_path / ".web-build-test"
    target.mkdir()
    stage.mkdir()
    (target / "index.html").write_text("old working UI")
    (stage / "index.html").write_text("new working UI")

    def denied(_path):
        raise PermissionError("simulated Windows cleanup ACL")

    monkeypatch.setattr(builder.shutil, "rmtree", denied)
    builder.publish(stage, target)
    assert (target / "index.html").read_text() == "new working UI"
    backups = list(tmp_path.glob(".web-previous-*"))
    assert len(backups) == 1
    assert (backups[0] / "index.html").read_text() == "old working UI"
    assert "retained for later cleanup" in capsys.readouterr().err


def test_lock_pins_all_runtime_dependencies_and_native_builder():
    lock = json.loads((builder.ROOT / "config/frontend-build.lock.json").read_text())
    assert {p["name"] for p in lock["packages"]} == {
        "react",
        "react-dom",
        "scheduler",
        "lucide-react",
    }
    assert lock["esbuild"]["version"] == "0.28.2"
    for package in [*lock["packages"], *lock["esbuild"]["platforms"].values()]:
        builder.registry_url(package["url"])
        assert len(base64.b64decode(package["integrity"].removeprefix("sha512-"))) == 64
