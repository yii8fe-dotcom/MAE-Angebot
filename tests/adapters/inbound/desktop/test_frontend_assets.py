import hashlib
import json

import pytest

from app.adapters.inbound.desktop.frontend_assets import source_digest, verify_bundle


def prepare(root):
    for name in (
        "frontend/src/App.tsx",
        "frontend/index.html",
        "frontend/tsconfig.json",
        "config/frontend-build.lock.json",
        "scripts/build_frontend.py",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"first line\nsecond line\n")
    web = root / "web"
    (web / "assets").mkdir(parents=True)
    files = {
        "index.html": b'<script src="/assets/app.js"></script>',
        "assets/app.js": b"document.title = 'MAE';",
    }
    for name, data in files.items():
        (web / name).write_bytes(data)
    manifest = {
        "schema_version": 1,
        "source_sha256": source_digest(root),
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }
    (web / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def test_shipped_bundle_validates_without_executing_tools(tmp_path):
    prepare(tmp_path)
    assert verify_bundle(tmp_path) == tmp_path / "web"


def test_windows_checkout_newlines_do_not_require_rebuild(tmp_path):
    prepare(tmp_path)
    source = tmp_path / "frontend/src/App.tsx"
    source.write_bytes(source.read_bytes().replace(b"\n", b"\r\n"))
    assert verify_bundle(tmp_path)
    (tmp_path / "frontend/src/App.test.tsx").write_text("Only a test changed")
    assert verify_bundle(tmp_path)


def test_changed_source_requires_new_bundle(tmp_path):
    prepare(tmp_path)
    (tmp_path / "frontend/src/App.tsx").write_text("Changed actual frontend")
    with pytest.raises(ValueError, match="Quellcodeänderungen"):
        verify_bundle(tmp_path)
    assert verify_bundle(tmp_path, check_sources=False)


@pytest.mark.parametrize("damage", ["changed", "missing", "extra", "manifest"])
def test_incomplete_or_changed_distribution_is_detected(tmp_path, damage):
    prepare(tmp_path)
    asset = tmp_path / "web/assets/app.js"
    if damage == "changed":
        asset.write_bytes(b"different bytes")
    elif damage == "missing":
        asset.unlink()
    elif damage == "extra":
        (tmp_path / "web/undeclared.txt").write_text("unexpected file")
    else:
        (tmp_path / "web/manifest.json").write_text("not JSON")
    with pytest.raises(ValueError):
        verify_bundle(tmp_path)


def test_manifest_cannot_reference_parent_files(tmp_path):
    manifest = prepare(tmp_path)
    manifest["files"]["../outside.txt"] = "0" * 64
    (tmp_path / "web/manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        verify_bundle(tmp_path)
