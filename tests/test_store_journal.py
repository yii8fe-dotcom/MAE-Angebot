import json
import sqlite3

import pytest

from app.adapters.inbound.api.project_view import project_view
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.workflow.demo import create_demo
from app.domain.evidence_models import CoverageRecord, EvidenceJob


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
    store = ProjectStore(tmp_path)
    project = store.get(project.id)
    job = project.analysis.jobs["job-1"]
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


def test_project_json_files_are_ignored_and_preserved(tmp_path):
    project = journal_project()
    path = tmp_path / f"{project.id}.json"
    original = project.model_dump_json().encode()
    path.write_bytes(original)
    store = ProjectStore(tmp_path)
    assert not store.projects
    store.save(journal_project())
    assert project.id not in ProjectStore(tmp_path).projects
    assert path.read_bytes() == original


def stored_rows(store, identifier):
    with store._connect() as db:
        return [
            db.execute(
                f"SELECT {columns}, CAST(payload AS BLOB) FROM {table} WHERE {key}=? ORDER BY 1",
                (identifier,),
            ).fetchall()
            for table, key, columns in (
                ("projects", "id", "id"),
                ("evidence_jobs", "project_id", "id"),
                ("evidence_coverage", "project_id", "id"),
                ("revisions", "project_id", "revision,reason,created_at"),
            )
        ]


@pytest.mark.parametrize(
    "table,field,value",
    [
        ("projects", "$.run.budget_strategy", "calibrated-v1"),
        ("projects", "$.private_field", "private project content"),
        ("projects", "$.run.private_field", "private run content"),
        (
            "projects",
            "$.analysis.jobs",
            {"job-1": {"id": "job-1", "kind": "comparison", "fingerprint": "old"}},
        ),
        ("projects", "$.analysis.coverage", {}),
        ("projects", "$.id", "mismatched-key"),
        ("evidence_jobs", "$.budget_strategy", "calibrated-v1"),
        ("evidence_jobs", "$.status", "private job content"),
        ("evidence_jobs", "$.id", "mismatched-job"),
        ("evidence_coverage", "$.end", "private coverage content"),
    ],
)
def test_incompatible_project_is_skipped_as_a_unit(tmp_path, caplog, table, field, value):
    store = ProjectStore(tmp_path)
    skipped, current = journal_project(), journal_project()
    skipped.run.status = "running"
    for project in (skipped, current):
        store.save(project)
    store.archive(skipped, "Revision before restart")
    key = "id" if table == "projects" else "project_id"
    with store._connect() as db:
        db.execute(
            f"UPDATE {table} SET payload=json_set(payload, ?, json(?)) WHERE {key}=?",
            (field, json.dumps(value), skipped.id),
        )
    before = stored_rows(store, skipped.id)
    current_before = stored_rows(store, current.id)
    restarted = ProjectStore(tmp_path)
    assert set(restarted.projects) == {current.id}
    assert stored_rows(restarted, skipped.id) == before
    assert stored_rows(restarted, current.id) == current_before
    assert len(caplog.messages) == 1
    assert skipped.id in caplog.messages[0] and "Error" in caplog.messages[0]
    assert "private" not in caplog.messages[0]
    current = restarted.get(current.id)
    current.name = "Edited after restart"
    current.analysis.jobs.clear()
    current.analysis.coverage.clear()
    restarted.save(current)
    assert stored_rows(restarted, skipped.id) == before
    with pytest.raises(sqlite3.IntegrityError):
        restarted.save(skipped)
    assert stored_rows(restarted, skipped.id) == before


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
