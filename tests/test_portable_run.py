import hashlib
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.adapters.outbound.persistence.portable_run import digest, hydrate_empty_data, open_store
from app.adapters.outbound.persistence.store import ProjectStore
from app.domain.evidence_models import EvidenceJob
from app.domain.models import Document, Project, Section


def recorded_bundle(tmp_path):
    source = tmp_path / "source"
    store = ProjectStore(source)
    content = b"Original offer text."
    document = Document(
        id="offer-doc",
        name="Offer.txt",
        kind="offer",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        original_path="assets/offer-doc/source.txt",
        sections=[Section(id="section", label="Offer", text=content.decode())],
    )
    original = source / document.original_path
    original.parent.mkdir(parents=True)
    original.write_bytes(content)
    project = Project(
        name="Recorded comparison",
        is_demo=False,
        documents=[document],
        requirements=[],
        suppliers=[],
        created_at="2026-09-20T10:00:00+00:00",
    )
    project.run.mode = "copilot"
    project.run.status = "completed_with_warnings"
    project.run.started_at = "2026-09-20T11:00:00+00:00"
    project.analysis.jobs["recorded-job"] = EvidenceJob(
        id="recorded-job",
        kind="comparison",
        fingerprint="original",
        status="completed",
        prompt="Original model input",
        result={"saved": True},
    )
    store.save(project)
    store.archive(project, "Recorded revision")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    members = {
        "run-01/final/project.json": project.model_dump_json().encode(),
        "provenance/oracle.json": b'{"separate": true}',
    }
    for path in source.rglob("*"):
        if path.is_file() and not path.name.endswith(("-wal", "-shm")):
            members["run-01/profile/data/" + path.relative_to(source).as_posix()] = (
                path.read_bytes()
            )
    archive = bundle / "run-archive.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
        for name, content in members.items():
            output.writestr(name, content)
    manifest = {
        "schema_version": 1,
        "display_name": project.name,
        "project_id": project.id,
        "run_id": project.run.id,
        "archive": archive.name,
        "files": {archive.name: {"sha256": digest(archive), "bytes": archive.stat().st_size}},
        # Packaged applications contain original assets in the verified archive,
        # not the separate repository input and report directories.
        "repository_inputs": {"testdata/unavailable.txt": {"sha256": "unavailable"}},
        "archive_members": {
            name: {"sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}
            for name, content in members.items()
        },
    }
    (bundle / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle, project


def test_first_start_uses_normal_project_and_retains_sources_jobs_and_times(tmp_path):
    bundle, expected = recorded_bundle(tmp_path)
    profile = tmp_path / "new-computer"
    profile.mkdir()
    settings = profile / "settings.json"
    settings.write_text("existing local credential settings", encoding="utf-8")
    target = profile / "data"
    assert hydrate_empty_data(target, bundle)
    # Hydration itself preserves every byte, including the archived save timestamp.
    assert digest(target / "projects.sqlite3") == digest(tmp_path / "source/projects.sqlite3")
    stored = open_store(target, bundle=bundle).latest()
    assert stored.id == expected.id
    assert stored.run.id == expected.run.id
    assert stored.created_at == expected.created_at
    assert stored.run.started_at == expected.run.started_at
    assert stored.is_demo is False
    assert stored.analysis.jobs == expected.analysis.jobs
    assert (target / expected.documents[0].original_path).read_bytes() == b"Original offer text."
    assert settings.read_text(encoding="utf-8") == "existing local credential settings"
    assert not (target / "oracle.json").exists()
    assert not (target / "saved-run.json").exists()


def test_restart_never_replaces_local_edits_or_revalidates_the_bundle(tmp_path):
    bundle, expected = recorded_bundle(tmp_path)
    target = tmp_path / "data"
    store = open_store(target, bundle=bundle)
    stored = store.get(expected.id)
    stored.name = "My local changes"
    store.save(stored)
    before = (target / "projects.sqlite3").read_bytes()
    (bundle / "MANIFEST.json").write_text("corrupted after installation", encoding="utf-8")
    assert hydrate_empty_data(target, bundle) is False
    assert (target / "projects.sqlite3").read_bytes() == before
    assert open_store(target, bundle=bundle).latest().name == "My local changes"


@pytest.mark.parametrize(
    "existing", ["legacy-project.json", "projects.sqlite3", "assets/source.txt"]
)
def test_existing_data_is_never_overwritten(tmp_path, existing):
    target = tmp_path / "data"
    path = target / existing
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"Existing user data")
    assert hydrate_empty_data(target, tmp_path / "missing-bundle") is False
    assert path.read_bytes() == b"Existing user data"


def test_corrupt_archive_never_publishes_a_partial_data_directory(tmp_path):
    bundle, _ = recorded_bundle(tmp_path)
    with (bundle / "run-archive.zip").open("ab") as archive:
        archive.write(b"corrupt")
    target = tmp_path / "data"
    with pytest.raises(ValueError, match="Prüfsumme"):
        hydrate_empty_data(target, bundle)
    assert not target.exists()
    assert not list(tmp_path.glob(".mae-hydrate-*"))


def test_normal_application_start_loads_archive_without_model_calls(tmp_path, monkeypatch):
    from app import main
    from app.adapters.outbound.persistence import portable_run
    from app.application.ports import model_provider

    bundle, expected = recorded_bundle(tmp_path)
    data = tmp_path / "data"
    monkeypatch.setenv("MAE_DATA_DIR", str(data))
    monkeypatch.setattr(portable_run, "DEFAULT_BUNDLE", bundle)

    def forbidden_client():
        raise AssertionError("Opening a recorded project must never request inference")

    monkeypatch.setattr(model_provider(), "new_client", forbidden_client)
    with TestClient(main.app, base_url="http://127.0.0.1") as client:
        listed = client.get("/api/projects").json()
        assert len(listed) == 1 and listed[0]["id"] == expected.id
        project = client.get("/api/projects/latest").json()
        assert project["is_demo"] is False
        assert project["run"]["mode"] == "copilot"
        source = client.get(f"/api/projects/{expected.id}/documents/offer-doc/original")
        assert source.content == b"Original offer text."
        exported = client.get(f"/api/projects/{expected.id}/json").json()
        assert exported["analysis"]["jobs"]["recorded-job"]["prompt"] == "Original model input"
        assert exported["run"]["started_at"] == expected.run.started_at


def test_empty_precreated_data_directory_is_initialized(tmp_path):
    bundle, expected = recorded_bundle(tmp_path)
    target = tmp_path / "data"
    target.mkdir()
    assert hydrate_empty_data(target, bundle)
    assert ProjectStore(target).latest().id == expected.id


def test_failed_project_integrity_check_leaves_original_directory_empty(tmp_path):
    bundle, _ = recorded_bundle(tmp_path)
    manifest_path = bundle / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text())
    archive_path = bundle / manifest["archive"]
    with zipfile.ZipFile(archive_path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    raw = json.loads(members["run-01/final/project.json"])
    raw["name"] = "Different project from the database"
    members["run-01/final/project.json"] = json.dumps(raw).encode()
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
            manifest["archive_members"][name] = {
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
            }
    manifest["files"][archive_path.name] = {
        "sha256": digest(archive_path),
        "bytes": archive_path.stat().st_size,
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    target = tmp_path / "data"
    target.mkdir()
    with pytest.raises(ValueError, match="Projekt-Export"):
        hydrate_empty_data(target, bundle)
    assert list(target.iterdir()) == []
    assert not list(tmp_path.glob(".mae-hydrate-*"))
