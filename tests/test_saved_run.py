import hashlib
import json
import zipfile

import pytest

from app.store import ProjectStore
from scripts.open_saved_run import DEFAULT_BUNDLE, digest, prepare_profile, verify_bundle


def small_bundle(tmp_path, extra=None):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    raw = {
        "id": "saved-project",
        "is_demo": False,
        "run": {"id": "saved-run", "mode": "copilot", "status": "completed_with_warnings"},
    }
    members = {"run-01/final/project.json": json.dumps(raw).encode()}
    if extra:
        members.update(extra)
    archive_path = bundle / "run-archive.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    manifest = {
        "schema_version": 1,
        "project_id": raw["id"],
        "run_id": raw["run"]["id"],
        "archive": archive_path.name,
        "repository_inputs": {},
        "files": {
            archive_path.name: {
                "bytes": archive_path.stat().st_size,
                "sha256": digest(archive_path),
            }
        },
        "archive_members": {
            name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in members.items()
        },
    }
    (bundle / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle


def test_recorded_run_restores_results_sources_and_preserves_existing_edits(tmp_path):
    archive_hash = digest(DEFAULT_BUNDLE / "run-archive.zip")
    profile = tmp_path / "adler"
    manifest, created = prepare_profile(DEFAULT_BUNDLE, profile)
    assert created
    store = ProjectStore(profile / "data")
    project = store.get(manifest["project_id"])
    assert project.is_demo is False
    assert project.run.mode == "copilot"
    assert project.run.status == "completed_with_warnings"
    assert len(project.requirements) == 374
    assert len(project.results) == 739
    assert project.matrix is not None
    criteria = [criterion for criterion in project.matrix.criteria if criterion.active]
    scores = project.matrix.scores
    assert len(criteria) == 20
    assert len(scores) == 60
    assert all(score.points is not None and 0 <= score.points <= 10 for score in scores)
    assert all(not score.confirmed for score in scores)
    assert any(score.warnings for score in scores)
    for criterion in criteria:
        ranked = [score for score in scores if score.criterion_id == criterion.id]
        assert len(ranked) == 3
        assert {score.supplier_id for score in ranked} == {
            supplier.id for supplier in project.suppliers
        }
        assert max(score.points for score in ranked) == 10
    assert len(project.analysis.comparison_sessions) == 9
    assert all(job.status != "running" for job in project.analysis.jobs.values())
    assert all(
        digest(profile / "data" / doc.original_path) == doc.sha256 for doc in project.documents
    )
    assert not (profile / "oracle").exists()
    assert not (profile / "copilot").exists()
    project.name = "Lokale Bearbeitung bleibt erhalten"
    store.save(project)
    database_hash = digest(profile / "data/projects.sqlite3")
    assert prepare_profile(DEFAULT_BUNDLE, profile)[1] is False
    assert digest(profile / "data/projects.sqlite3") == database_hash
    assert digest(DEFAULT_BUNDLE / "run-archive.zip") == archive_hash


def test_changed_archive_is_rejected_before_profile_creation(tmp_path):
    bundle = small_bundle(tmp_path)
    with (bundle / "run-archive.zip").open("ab") as stream:
        stream.write(b"unexpected change")
    profile = tmp_path / "profile"
    with pytest.raises(ValueError, match="Prüfsumme"):
        prepare_profile(bundle, profile)
    assert not profile.exists()


@pytest.mark.parametrize(
    "name",
    [
        "../outside.txt",
        "run-01/profile/data/../../outside.txt",
        "C:/outside.txt",
        "run-01\\outside.txt",
    ],
)
def test_archive_paths_cannot_leave_destination(tmp_path, name):
    bundle = small_bundle(tmp_path, {name: b"must not be extracted"})
    with pytest.raises(ValueError, match="Archiv"):
        verify_bundle(bundle)
    assert not (tmp_path / "outside.txt").exists()


def test_existing_unrelated_profile_is_never_overwritten(tmp_path):
    bundle = small_bundle(tmp_path)
    profile = tmp_path / "my-profile"
    profile.mkdir()
    original = profile / "keep.txt"
    original.write_text("existing work", encoding="utf-8")
    with pytest.raises(ValueError, match="Profilordner gehört nicht"):
        prepare_profile(bundle, profile)
    assert original.read_text(encoding="utf-8") == "existing work"
    assert list(profile.iterdir()) == [original]
