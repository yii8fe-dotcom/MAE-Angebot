import json

import pytest

from app.demo import create_demo
from app.evidence_models import CoverageRecord, EvidenceJob
from app.project_view import project_view
from app.store import ProjectStore


def journal_project():
    project = create_demo()
    project.analysis.jobs["job-1"] = EvidenceJob(
        id="job-1",
        kind="comparison",
        fingerprint="source-version",
        prompt="Original source content " * 2000,
    )
    project.analysis.coverage["record-1"] = CoverageRecord(
        document_id="offer-1",
        section_id="page-1",
        fragment_id="fragment-1",
        start=0,
        end=100,
        phase="comparison",
        job_id="job-1",
        complete=True,
    )
    return project


def test_journal_roundtrip_updates_and_removal(tmp_path):
    store = ProjectStore(tmp_path)
    project = journal_project()
    store.save(project)
    with store._connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)  # NORMAL on each connection
        snapshot = json.loads(db.execute("SELECT payload FROM projects").fetchone()[0])
        assert "jobs" not in snapshot["analysis"] and "coverage" not in snapshot["analysis"]
    job = project.analysis.jobs["job-1"]
    job.attempts = 1
    job.status = "completed"
    job.result = {"complete": True, "quotes": ["Evidence remains complete"]}
    store.save(project)
    restored = ProjectStore(tmp_path).get(project.id)
    assert restored.analysis == project.analysis
    project.analysis.coverage = {}
    store.save(project)
    assert not ProjectStore(tmp_path).get(project.id).analysis.coverage
    project.analysis.jobs = {}
    store.save(project)
    assert not ProjectStore(tmp_path).get(project.id).analysis.jobs


def test_unchanged_jobs_are_not_reserialized_per_checkpoint(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path)
    project = journal_project()
    job = project.analysis.jobs["job-1"]
    job.status = "completed"
    job.result = {"complete": True}
    store.save(project)
    original = EvidenceJob.model_dump_json
    calls = []

    def counted(self, **kwargs):
        calls.append(self.id)
        return original(self, **kwargs)

    monkeypatch.setattr(EvidenceJob, "model_dump_json", counted)
    for _ in range(8):
        store.save(project)
    assert calls == []
    # Replacing a job object, even with the same ID, must persist the new payload.
    project.analysis.jobs["job-1"] = job.model_copy(update={"prompt": "replacement prompt"})
    store.save(project)
    assert calls == ["job-1"]
    assert (
        ProjectStore(tmp_path).get(project.id).analysis.jobs["job-1"].prompt == "replacement prompt"
    )


def test_commit_failure_rolls_back_archive_current_and_journal(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path)
    previous = journal_project()
    store.save(previous)
    updated = previous.model_copy(deep=True)
    updated.revision += 1
    updated.analysis.jobs["job-1"].status = "completed"
    original = store._write

    def fail_after_write(db, project):
        original(db, project)
        raise OSError("simulated disk failure")

    monkeypatch.setattr(store, "_write", fail_after_write)
    with pytest.raises(OSError, match="simulated"):
        store.commit(previous, updated, "Failed revision")
    assert store.get(previous.id) is previous
    restored_store = ProjectStore(tmp_path)
    assert restored_store.get(previous.id).revision == previous.revision
    assert restored_store.get(previous.id).analysis.jobs["job-1"].status == "running"
    assert restored_store.revisions(previous.id) == []


def test_old_embedded_sqlite_journal_migrates_without_loss(tmp_path):
    store = ProjectStore(tmp_path)
    project = journal_project()
    with store._connect() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", (project.id, project.model_dump_json()))
    restored = ProjectStore(tmp_path)
    assert restored.get(project.id).analysis == project.analysis
    assert ProjectStore(tmp_path).get(project.id).analysis == project.analysis


def test_summary_retains_results_counts_and_full_audit_source():
    project = journal_project()
    summary = project_view(project, True)
    assert not summary["analysis"]["jobs"]
    assert summary["analysis"]["job_counts"] == {"running": 1}
    assert summary["analysis"]["coverage_counts"] == {"comparison": 1}
    assert summary["analysis"]["coverage_completed_counts"] == {"comparison": 1}
    assert summary["analysis"]["covered_sections"] == 1
    assert summary["results"] == project.model_dump()["results"]
    assert project_view(project) is project
    assert project.analysis.jobs["job-1"].prompt
