import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest
from test_matrix_api import import_project, seed_evidence

from app.matrix_models import MandatoryReview
from app.models import Project
from app.project_changes import record_change
from app.store import ProjectStore


def upload_document(
    client, identifier, data, *, kind="offer", supplier_id="", replaces="", filename="new.txt"
):
    return client.post(
        f"/api/projects/{identifier}/documents",
        data={"kind": kind, "supplier_id": supplier_id, "replaces_document_id": replaces},
        files={"file": (filename, data)},
    )


def test_offer_append_and_replace_preserve_ownership_originals_and_other_supplier_results(client):
    stored = seed_evidence(client, import_project(client))
    sid, other = [s.id for s in stored.suppliers]
    primary = stored.suppliers[0].document_id
    primary_data = client.get(f"/api/projects/{stored.id}/documents/{primary}/original").content
    before_matrix_revision = stored.matrix.revision
    appended = upload_document(
        client,
        stored.id,
        b"Supplier supplement: cycle includes every loading operation.",
        supplier_id=sid,
    )
    assert appended.status_code == 200, appended.text
    after = appended.json()
    assert len(after["suppliers"][0]["document_ids"]) == 2
    assert after["suppliers"][0]["document_id"] == primary
    assert {r["supplier_id"] for r in after["results"]} == {other}
    assert all(not s["confirmed"] for s in after["matrix"]["scores"])
    assert after["matrix"]["revision"] > before_matrix_revision
    assert "seed-job" in after["analysis"]["jobs"]
    wrong_owner = upload_document(
        client,
        stored.id,
        b"Must never replace another supplier offer.",
        supplier_id=other,
        replaces=primary,
    )
    assert wrong_owner.status_code == 400
    assert client.get(f"/api/projects/{stored.id}").json() == after
    replacement_bytes = b"Supplier replacement: complete operating cycle is now 7 seconds."
    replaced = upload_document(
        client,
        stored.id,
        replacement_bytes,
        supplier_id=sid,
        replaces=primary,
        filename="replacement.txt",
    )
    assert replaced.status_code == 200, replaced.text
    revised = replaced.json()
    old_doc = next(d for d in revised["documents"] if d["id"] == primary)
    new_doc = next(d for d in revised["documents"] if d["replaces_document_id"] == primary)
    assert not old_doc["active"] and new_doc["active"]
    assert new_doc["revision"] == old_doc["revision"] + 1
    assert revised["suppliers"][0]["document_id"] == new_doc["id"]
    assert primary not in revised["suppliers"][0]["document_ids"]
    assert (
        client.get(f"/api/projects/{stored.id}/documents/{primary}/original").content
        == primary_data
    )
    assert (
        client.get(f"/api/projects/{stored.id}/documents/{new_doc['id']}/original").content
        == replacement_bytes
    )


def test_reference_addendum_invalidates_every_supplier_but_retains_versioned_originals(client):
    stored = seed_evidence(client, import_project(client))
    ref = next(d for d in stored.documents if d.kind == "reference")
    response = upload_document(
        client,
        stored.id,
        b"Reference addendum: global temperature condition is 25 degrees.",
        kind="reference",
    )
    assert response.status_code == 200
    updated = response.json()
    assert not updated["results"]
    assert not updated["analysis"]["reference_complete"]
    assert len([d for d in updated["documents"] if d["kind"] == "reference" and d["active"]]) == 2
    assert next(d for d in updated["documents"] if d["id"] == ref.id)["active"]
    assert all(not s["confirmed"] for s in updated["matrix"]["scores"])
    versions = client.get(f"/api/projects/{stored.id}/revisions").json()
    archived = client.get(f"/api/projects/{stored.id}/revisions/{versions[0]['revision']}")
    assert archived.status_code == 200 and len(archived.json()["results"]) == 2


def test_document_limits_unknown_supplier_and_invalid_replacement_have_no_project_side_effect(
    client,
):
    project = import_project(client, offers=8)
    base = f"/api/projects/{project['id']}"
    for data in (
        {"supplier_id": "unknown"},
        {},
        {"supplier_id": "supplier-0", "replaces": "missing"},
    ):
        rejected = upload_document(
            client, project["id"], b"A unique ninth supplier document.", **data
        )
        assert rejected.status_code == 400
        assert client.get(base).json() == project
    valid = upload_document(
        client,
        project["id"],
        b"Existing supplier appendix, no new supplier.",
        supplier_id="supplier-0",
    )
    assert valid.status_code == 200 and len(valid.json()["suppliers"]) == 8


def test_human_review_enforces_quote_scope_archives_ai_and_invalidates_relative_scores(client):
    stored = seed_evidence(client, import_project(client))
    old = stored.results[0].model_dump()
    own = old["evidence"][0]
    wrong = stored.results[1].evidence[0].model_dump()
    path = f"/api/projects/{stored.id}/results/review"
    review = {
        "requirement_id": old["requirement_id"],
        "supplier_id": old["supplier_id"],
        "status": "partial",
        "rationale": "Human inspection identified a condition requiring clarification.",
        "evidence": [wrong],
        "clarification": "Verify complete handling duration.",
        "reviewer": "Test reviewer",
    }
    assert client.put(path, json=review).status_code == 400
    assert client.app.state.store.get(stored.id).results[0].model_dump() == old
    review["evidence"] = [own]
    response = client.put(path, json=review)
    assert response.status_code == 200, response.text
    result = next(r for r in response.json()["results"] if r["supplier_id"] == old["supplier_id"])
    assert result["reviewer"] == "Test reviewer" and result["reviewed_at"]
    assert result["input_fingerprint"] == old["input_fingerprint"]
    assert all(not s["confirmed"] for s in response.json()["matrix"]["scores"])
    archived = client.get(f"/api/projects/{stored.id}/revisions/{stored.revision}").json()
    assert archived["results"][0] == old
    assert archived["results"][0]["reviewer"] == ""
    review["rationale"] = "Second independently documented human correction."
    assert client.put(path, json=review).status_code == 200
    assert client.get(f"/api/projects/{stored.id}/revisions/{stored.revision}").json() == archived


def test_replaced_offer_cannot_be_used_for_new_human_evidence(client):
    stored = seed_evidence(client, import_project(client))
    old = stored.results[0]
    sid = old.supplier_id
    old_id = old.evidence[0].document_id
    response = upload_document(
        client,
        stored.id,
        b"New contract version supersedes all old cycle conditions.",
        supplier_id=sid,
        replaces=old_id,
    )
    assert response.status_code == 200
    review = old.model_dump(
        include={
            "requirement_id",
            "supplier_id",
            "status",
            "rationale",
            "evidence",
            "clarification",
        }
    )
    review["reviewer"] = "Test reviewer"
    assert client.put(f"/api/projects/{stored.id}/results/review", json=review).status_code == 400


def test_revision_lookup_and_sqlite_restart_keep_history_immutable(client):
    stored = seed_evidence(client, import_project(client))
    previous = stored.model_dump()
    body = stored.matrix.model_dump()
    body["scenarios"][0]["name"] = "Alternative weight scenario"
    response = client.put(f"/api/projects/{stored.id}/matrix", json=body)
    assert response.status_code == 200
    data_dir = client.app.state.store.directory
    restarted = ProjectStore(data_dir)
    archived = restarted.revision(stored.id, previous["revision"])
    assert archived == previous
    archived["name"] = "Attempted mutation of returned dictionary"
    assert restarted.revision(stored.id, previous["revision"])["name"] == previous["name"]
    current = restarted.get(stored.id)
    forged = Project.model_validate(previous)
    forged.name = "Attempted overwrite of immutable archive"
    restarted.archive(forged, "Do not overwrite")
    assert restarted.revision(stored.id, previous["revision"])["name"] == previous["name"]
    assert current.revision == previous["revision"] + 1
    assert client.get(f"/api/projects/{stored.id}/revisions/999999").status_code == 404


def test_legacy_json_migration_retains_file_and_uses_sqlite_afterward(tmp_path, client):
    source = import_project(client)
    migration_dir = tmp_path / "legacy"
    migration_dir.mkdir()
    project = Project.model_validate(source)
    legacy = migration_dir / f"{project.id}.json"
    legacy.write_text(project.model_dump_json(), encoding="utf-8")
    original_bytes = legacy.read_bytes()
    store = ProjectStore(migration_dir)
    assert store.get(project.id).matrix.template.sha256 == source["matrix"]["template"]["sha256"]
    assert legacy.read_bytes() == original_bytes
    updated = store.get(project.id).model_copy(deep=True)
    updated.name = "SQLite takes precedence over retained legacy JSON"
    store.save(updated)
    assert ProjectStore(migration_dir).get(project.id).name == updated.name
    assert legacy.read_bytes() == original_bytes


def test_client_cannot_manipulate_server_owned_reference_mapping(client):
    stored = seed_evidence(client, import_project(client))
    body = deepcopy(stored.matrix.model_dump())
    body["criteria"][0]["requirement_ids"] = ["invented-unlinked-reference"]
    response = client.put(f"/api/projects/{stored.id}/matrix", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["matrix"]["criteria"][0]["requirement_ids"] == ["atomic-1"]
    assert response.json()["requirements"][0]["criterion_ids"] == [stored.matrix.criteria[0].id]
    assert all(s["confirmed"] for s in response.json()["matrix"]["scores"])


def test_concurrent_matrix_writes_use_revision_compare_and_swap(client, monkeypatch):
    from app.routes import matrix as matrix_routes

    project = import_project(client)
    barrier = Barrier(2)
    original = matrix_routes.record_change

    def synchronized_commit(store, previous, updated, reason):
        barrier.wait(timeout=10)
        return original(store, previous, updated, reason)

    monkeypatch.setattr(matrix_routes, "record_change", synchronized_commit)
    first, second = deepcopy(project["matrix"]), deepcopy(project["matrix"])
    first["scenarios"][0]["name"] = "Concurrent first scenario"
    second["scenarios"][0]["name"] = "Concurrent second scenario"
    endpoint = f"/api/projects/{project['id']}/matrix"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.put, endpoint, json=body) for body in (first, second)]
        responses = [future.result(timeout=20) for future in futures]
    assert sorted(r.status_code for r in responses) == [200, 400], (
        "Exactly one concurrent write may commit the same expected matrix revision"
    )
    updated = client.get(f"/api/projects/{project['id']}").json()
    assert updated["revision"] == project["revision"] + 1
    assert len(updated["history"]) == len(project["history"]) + 1


def test_offer_revision_invalidates_affected_must_review_and_reference_change_all(client):
    stored = seed_evidence(client, import_project(client))
    stored.matrix.mandatory_reviews = [
        MandatoryReview(
            supplier_id=s.id,
            mandatory_id=stored.matrix.mandatory[0].id,
            status="fulfilled",
            confirmed=True,
            rationale="Confirmed source",
        )
        for s in stored.suppliers
    ]
    client.app.state.store.save(stored)
    response = upload_document(
        client,
        stored.id,
        b"Revised supplier machine safety certificate.",
        supplier_id=stored.suppliers[0].id,
        replaces=stored.suppliers[0].document_id,
    )
    assert response.status_code == 200
    reviews = {r["supplier_id"]: r for r in response.json()["matrix"]["mandatory_reviews"]}
    assert not reviews[stored.suppliers[0].id]["confirmed"]
    assert reviews[stored.suppliers[1].id]["confirmed"]
    assert reviews[stored.suppliers[0].id]["rationale"] == "Confirmed source"
    assert "costs" not in response.json()["matrix"]
    next_response = upload_document(
        client,
        stored.id,
        b"Global reference amendment changes machine safety requirements.",
        kind="reference",
    )
    assert next_response.status_code == 200
    assert all(not r["confirmed"] for r in next_response.json()["matrix"]["mandatory_reviews"])


def test_weight_only_change_keeps_confirmed_scores(client):
    stored = seed_evidence(client, import_project(client))
    body = stored.matrix.model_dump()
    body["scenarios"][0]["main"] = {
        "quality": 0.4,
        "performance": 0.3,
        "service": 0.1,
        "supplier": 0.2,
    }
    body["scenarios"][0]["mode"] = "direct"
    response = client.put(f"/api/projects/{stored.id}/matrix", json=body)
    assert response.status_code == 200, response.text
    assert all(s["confirmed"] for s in response.json()["matrix"]["scores"])


def test_revision_and_journals_roll_back_together_on_failed_project_write(client):
    previous = seed_evidence(client, import_project(client))
    store = client.app.state.store
    original = previous.model_dump()
    updated = previous.model_copy(deep=True)
    updated.name = "Must not be published"
    updated.analysis.jobs.clear()
    with sqlite3.connect(store.database) as database:
        persisted = database.execute(
            "SELECT payload FROM projects WHERE id=?", (previous.id,)
        ).fetchone()
        journal = database.execute(
            "SELECT id,payload FROM evidence_jobs WHERE project_id=? ORDER BY id", (previous.id,)
        ).fetchall()
        database.execute(
            "CREATE TRIGGER reject_project_update BEFORE UPDATE ON projects "
            "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
        )
    try:
        with pytest.raises(sqlite3.IntegrityError, match="simulated write failure"):
            record_change(store, previous, updated, "Simulated failure")
        assert store.get(previous.id).model_dump() == original
        assert store.revisions(previous.id) == []
        with sqlite3.connect(store.database) as database:
            assert (
                database.execute(
                    "SELECT payload FROM projects WHERE id=?", (previous.id,)
                ).fetchone()
                == persisted
            )
            assert (
                database.execute(
                    "SELECT id,payload FROM evidence_jobs WHERE project_id=? ORDER BY id",
                    (previous.id,),
                ).fetchall()
                == journal
            )
    finally:
        with sqlite3.connect(store.database) as database:
            database.execute("DROP TRIGGER reject_project_update")
    restored = ProjectStore(store.directory).get(previous.id)
    assert restored.name == original["name"] and "seed-job" in restored.analysis.jobs
