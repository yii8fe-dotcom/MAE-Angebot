from copy import deepcopy
from io import BytesIO

import pytest
from openpyxl import load_workbook

from app.domain.evidence_models import EvidenceJob
from app.domain.matrix_models import ScoreReview
from app.domain.models import Evidence, Requirement, Result
from tests.adapters.outbound.documents.test_matrix_import import matrix_bytes


def import_project(client, offers=2, profile_id="", change=None):
    files = [
        ("catalog", ("Matrix.xlsm", matrix_bytes(change=change))),
        ("reference", ("Reference.txt", b"The complete cycle must include loading and unloading.")),
        *[
            (
                "offers",
                (
                    f"Supplier-{i}.txt",
                    f"Supplier {i} promises a complete cycle of {8 + i} seconds including handling.".encode(),
                ),
            )
            for i in range(offers)
        ],
    ]
    response = client.post(
        "/api/projects/import",
        data={"name": "Matrix project", "profile_id": profile_id},
        files=files,
    )
    assert response.status_code == 200, response.text
    return response.json()


def seed_evidence(client, project):
    stored = client.app.state.store.get(project["id"])
    reference = next(d for d in stored.documents if d.kind == "reference")
    criterion = stored.matrix.criteria[0]
    requirement = Requirement(
        id="atomic-1",
        title="Complete cycle",
        text=reference.sections[0].text,
        priority="Soll",
        source=f"{reference.id}/{reference.sections[0].id}",
        criterion_ids=[criterion.id],
        evidence=[
            Evidence(
                document_id=reference.id,
                section_id=reference.sections[0].id,
                quote=reference.sections[0].text,
            )
        ],
    )
    stored.requirements = [requirement]
    criterion.requirement_ids = [requirement.id]
    stored.results = []
    stored.matrix.scores = []
    for supplier in stored.suppliers:
        doc = next(d for d in stored.documents if d.id == supplier.document_id)
        stored.results.append(
            Result(
                requirement_id=requirement.id,
                supplier_id=supplier.id,
                status="fulfilled",
                rationale="The original offer explicitly includes the required handling.",
                evidence=[
                    Evidence(
                        document_id=doc.id,
                        section_id=doc.sections[0].id,
                        quote=doc.sections[0].text,
                    )
                ],
                mode="copilot",
                model="offline-test",
                input_fingerprint=f"pair-{supplier.id}",
            )
        )
        stored.matrix.scores.append(
            ScoreReview(
                supplier_id=supplier.id,
                criterion_id=criterion.id,
                points=10,
                rationale="Manual comparison following the agreed criterion rubric.",
                confirmed=True,
            )
        )
    stored.analysis.jobs["seed-job"] = EvidenceJob(
        id="seed-job",
        kind="comparison",
        status="completed",
        fingerprint="original-source-hash",
        result={"complete": True},
    )
    stored.analysis.reference_complete = stored.analysis.offers_complete = True
    client.app.state.store.save(stored)
    return stored


def test_matrix_preview_effective_project_edits_and_eight_offers(client):
    def change(book):
        book["02_Criterion_Quality"]["E5"] = "Project-specific stability"
        book["02_Criterion_Quality"]["F5"] = "Explicit machine-specific explanation"

    preview = client.post(
        "/api/matrix/preview", files={"file": ("Matrix.xlsm", matrix_bytes(change=change))}
    )
    assert preview.status_code == 200
    assert len(preview.json()["profiles"]) == 13
    assert preview.json()["current_criteria"][0]["title"] == "Project-specific stability"
    imported = import_project(client, offers=8, change=change)
    assert len(imported["suppliers"]) == 8
    assert (
        imported["matrix"]["criteria"][0]["explanation"] == "Explicit machine-specific explanation"
    )
    assert (
        imported["matrix"]["template"]["profiles"][0]["criteria"][0]["title"]
        != "Project-specific stability"
    )
    selected = import_project(client, profile_id="cgp-04")
    assert selected["matrix"]["profile_id"] == "cgp-04"
    assert len(selected["matrix"]["criteria"]) == 28
    original = client.get(
        f"/api/projects/{imported['id']}/documents/{imported['documents'][0]['id']}/original"
    )
    assert original.status_code == 200 and original.content.startswith(b"PK")


def test_weight_only_update_preserves_source_results_jobs_and_never_calls_model(
    client, monkeypatch
):
    project = import_project(client)
    stored = seed_evidence(client, project)
    original_results = [r.model_dump() for r in stored.results]
    original_jobs = {key: value.model_dump() for key, value in stored.analysis.jobs.items()}
    calls = []

    async def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("A weight edit must not invoke a model")

    monkeypatch.setattr(
        "app.application.analysis.tasks.structured_tasks.isolated_json_call", forbidden
    )
    body = stored.matrix.model_dump()
    body["scenarios"][0]["mode"] = "direct"
    body["scenarios"][0]["main"] = {
        "quality": 0.4,
        "performance": 0.3,
        "service": 0.1,
        "supplier": 0.2,
    }
    response = client.put(f"/api/projects/{stored.id}/matrix", json=body)
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["results"] == original_results
    assert updated["analysis"]["jobs"] == original_jobs
    assert updated["matrix"]["scores"][0]["confirmed"]
    assert updated["matrix"]["revision"] == stored.matrix.revision + 1
    assert not calls
    decision = client.get(f"/api/projects/{stored.id}/decision")
    assert decision.status_code == 200
    assert not decision.json()["complete"]
    assert all(row["rank"] == 1 and row["provisional"] for row in decision.json()["rows"])
    assert 0 < decision.json()["comparison_coverage"] < 1


def test_stale_matrix_revision_and_mutated_template_are_rejected_without_changes(client):
    project = import_project(client)
    body = deepcopy(project["matrix"])
    path = f"/api/projects/{project['id']}/matrix"
    changed = deepcopy(body)
    changed["template"]["profiles"][0]["name"] = "Modified original template"
    assert client.put(path, json=changed).status_code == 400
    first = client.put(path, json=body)
    assert first.status_code == 200
    assert client.put(path, json=body).status_code == 400
    current = client.get(f"/api/projects/{project['id']}").json()
    assert current["matrix"]["revision"] == first.json()["matrix"]["revision"]
    assert current["matrix"]["template"] == body["template"]


def test_profile_change_preserves_comparisons_and_resets_mapping_and_scores(client):
    stored = seed_evidence(client, import_project(client))
    path = f"/api/projects/{stored.id}"
    before = stored.model_dump()
    preview = client.post(path + "/matrix/profile-preview", json={"profile_id": "cgp-04"})
    assert preview.status_code == 200
    plan = preview.json()
    assert plan["added"] and plan["changed"]
    assert client.get(path).json() == before
    response = client.put(path + "/matrix", json=plan["configuration"])
    assert response.status_code == 200, response.text
    after = response.json()
    assert after["matrix"]["profile_id"] == "cgp-04"
    assert all(c["id"].startswith("cgp-04:") for c in after["matrix"]["criteria"])
    assert after["results"] == before["results"]
    assert not after["matrix"]["scores"]
    assert not after["requirements"][0]["criterion_ids"]
    assert "seed-job" in after["analysis"]["jobs"]
    assert after["analysis"]["reference_complete"]


@pytest.mark.parametrize("edit", ["add", "text", "remove", "mapping"])
def test_manual_edit_only_invalidates_its_own_judgments_and_dependent_points(client, edit):
    from app.application.analysis.pipeline.catalogue_comparison import pair_key
    from app.domain.evidence_models import ComparisonReceipt
    from app.domain.matrix_models import ManualRequirement

    project = seed_evidence(client, import_project(client))
    first, second = project.matrix.criteria[:2]
    manual = ManualRequirement(
        id="manual-local", title="Support", text="Reply within 24 h", criterion_ids=[second.id]
    )
    if edit != "add":
        project.matrix.manual_requirements.append(manual)
        project.requirements.append(Requirement(**manual.model_dump(), source="Manual"))
        project.results.extend(
            [r.model_copy(update={"requirement_id": manual.id}) for r in project.results]
        )
    for r in project.results:
        project.analysis.comparison_receipts[pair_key(r.supplier_id, r.requirement_id)] = (
            ComparisonReceipt(
                input_fingerprint=r.input_fingerprint, output_fingerprint="out", job_id="job"
            )
        )
    project.matrix.scores.extend(
        [s.model_copy(update={"criterion_id": second.id}) for s in project.matrix.scores]
    )
    client.app.state.store.save(project)
    body = project.matrix.model_dump()
    if edit == "add":
        body["manual_requirements"].append(manual.model_dump())
    elif edit == "remove":
        body["manual_requirements"].clear()
    elif edit == "text":
        body["manual_requirements"][0]["text"] = "Reply within 2 h"
    else:
        body["manual_requirements"][0]["criterion_ids"] = [first.id]
    response = client.put(f"/api/projects/{project.id}/matrix", json=body)
    assert response.status_code == 200, response.text
    expected = [r for r in project.results if r.requirement_id != manual.id or edit == "mapping"]
    updated = response.json()
    assert updated["results"] == [r.model_dump() for r in expected]
    assert set(updated["analysis"]["comparison_receipts"]) == {
        pair_key(r.supplier_id, r.requirement_id) for r in expected
    }
    assert {s["criterion_id"] for s in updated["matrix"]["scores"]} == (
        set() if edit == "mapping" else {first.id}
    )
    effective = {r["id"]: r for r in updated["requirements"]}
    if edit == "remove":
        assert manual.id not in effective
    else:
        entry = body["manual_requirements"][0]
        assert effective[manual.id]["text"] == entry["text"]
        assert effective[manual.id]["criterion_ids"] == entry["criterion_ids"]
    assert updated["requirements"][0]["criterion_ids"] == [first.id]


def test_weight_preview_accepts_unsaved_criteria_without_mutating_project(client):
    project = import_project(client)
    body = deepcopy(project["matrix"]["scenarios"][0])
    criteria = deepcopy(project["matrix"]["criteria"])
    removed = criteria[0]["id"]
    criteria[0]["active"] = False
    body["criteria"] = criteria
    preview = client.post(f"/api/projects/{project['id']}/matrix/weights/preview", json=body)
    assert preview.status_code == 200, preview.text
    sub = preview.json()["sub"]
    assert removed not in sub
    remaining = [c["id"] for c in criteria if c["group_id"] == "quality" and c["active"]]
    assert sum(sub[key] for key in remaining) == pytest.approx(1)
    assert client.get(f"/api/projects/{project['id']}").json()["matrix"] == project["matrix"]


def test_running_analysis_rejects_matrix_and_document_mutations(client):
    project = import_project(client)
    stored = client.app.state.store.get(project["id"])
    stored.run.status = "running"
    client.app.state.store.save(stored)
    base = f"/api/projects/{stored.id}"
    assert client.put(base + "/matrix", json=stored.matrix.model_dump()).status_code == 400
    upload = client.post(
        base + "/documents",
        data={"kind": "reference"},
        files={"file": ("addendum.txt", b"Another valid requirement.")},
    )
    assert upload.status_code == 400
    stored.run.status = "paused"
    client.app.state.store.save(stored)


def test_export_keeps_unknown_points_weight_types_and_full_long_narratives(client):
    stored = seed_evidence(client, import_project(client))
    long_rationale = "Detailed explanation with all qualifying conditions. " * 1200
    stored.results[0].status = "partial"
    stored.results[0].rationale = long_rationale
    stored.results[1].status = "not_evidenced"
    stored.matrix.scores[0].points = None
    stored.matrix.scores[0].confirmed = False
    client.app.state.store.save(stored)
    response = client.get(f"/api/projects/{stored.id}/report")
    assert response.status_code == 200, response.text
    book = load_workbook(BytesIO(response.content), data_only=False)
    assert {
        "Kriterien und Beiträge",
        "Gewichtungsszenarien",
        "Einzelne Quellenbelege",
        "Langtexte",
    } <= set(book.sheetnames)
    assert book["Kriterien und Beiträge"]["I2"].data_type == "n"
    assert book["Kriterien und Beiträge"]["M2"].value is None
    assert "Teilweise" in book["Kriterien und Beiträge"]["L2"].value
    assert "Nicht belegt" in book["Kriterien und Beiträge"]["L3"].value
    marker = book["Bewertungen und Belege"]["D2"].value
    identifier = marker.split(" / ")[-1]
    parts = [
        (row[1].value, row[2].value)
        for row in book["Langtexte"].iter_rows(min_row=2)
        if row[0].value == identifier
    ]
    assert "".join(text for _, text in sorted(parts)) == long_rationale
    assert book["Einzelne Quellenbelege"].max_row == 3
    assert book["Entscheidung"]["E2"].value is None
