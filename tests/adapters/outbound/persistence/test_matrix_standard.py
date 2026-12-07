import asyncio
import io
import json
from copy import deepcopy

import pytest
from openpyxl import load_workbook

from app.adapters.outbound.persistence.matrix_standard import MatrixStandardStore, bundled_template
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.domain.matrix_models import ManualRequirement
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project


def create_standard_project(
    client, profile="cgp-01", requirements=None, revision=None, weights=None
):
    revision = revision or client.get("/api/matrix/standard").json()["revision"]
    return client.post(
        "/api/projects/import",
        data={
            "name": "Standard comparison",
            "profile_id": profile,
            "standard_revision": revision,
            "manual_requirements": json.dumps(requirements or []),
            **({"weights": json.dumps(weights)} if weights is not None else {}),
        },
        files=[
            ("reference", ("Reference.txt", b"The cycle must take at most ten seconds.")),
            ("offers", ("Supplier.txt", b"The cycle takes nine seconds including handling.")),
        ],
    )


def manual(identifier="manual-example", **kwargs):
    return {
        "id": identifier,
        "title": "Service",
        "text": "Remote service within two hours.",
        "priority": "Soll",
        "criterion_ids": [],
        **kwargs,
    }


def test_bundled_profiles_create_independent_projects_without_excel(client):
    catalogue = client.get("/api/matrix/standard").json()
    assert len(catalogue["profiles"]) == 15
    assert catalogue["source"] == "CGP_ohne_TCO_Decision_Risk(1).xlsx"
    for profile in catalogue["profiles"]:
        response = create_standard_project(client, profile["id"])
        assert response.status_code == 200, response.text
        project = response.json()
        assert project["matrix"]["criteria"] == profile["criteria"]
        assert project["matrix"]["scenarios"][0] == profile["weights"]
        assert project["matrix"]["standard_snapshot"]["revision"] == 1
        assert not project["matrix"]["scores"] and not project["results"]
        assert project["documents"][0]["name"].endswith(".json")
        original = client.get(
            f"/api/projects/{project['id']}/documents/{project['documents'][0]['id']}/original"
        )
        assert original.status_code == 200
        assert original.json()["template"]["sha256"] == bundled_template().sha256
    template = bundled_template()
    template.profiles.clear()
    assert len(bundled_template().profiles) == 15


def test_creation_accepts_project_weights_without_changing_standard_or_other_projects(client):
    catalogue = client.get("/api/matrix/standard").json()
    profile = catalogue["profiles"][0]
    original = create_standard_project(client).json()
    weights = deepcopy(profile["weights"])
    weights["mode"] = "direct"
    weights["main"] = {"quality": 0.4, "performance": 0.3, "service": 0.1, "supplier": 0.2}
    quality = [c["id"] for c in profile["criteria"] if c["group_id"] == "quality"]
    weights["sub"].update({key: (1 if i == 0 else 0) for i, key in enumerate(quality)})
    response = create_standard_project(client, weights=weights)
    assert response.status_code == 200, response.text
    assert response.json()["matrix"]["scenarios"][0] == weights
    assert client.get("/api/matrix/standard").json() == catalogue
    assert client.get(f"/api/projects/{original['id']}").json()["matrix"] == original["matrix"]
    assert create_standard_project(client).json()["matrix"]["scenarios"][0] == profile["weights"]


@pytest.mark.parametrize("invalid", ["main_sum", "sub_sum", "unknown", "missing", "scenario"])
def test_invalid_creation_weights_do_not_create_a_project(client, invalid):
    weights = deepcopy(client.get("/api/matrix/standard").json()["profiles"][0]["weights"])
    if invalid == "main_sum":
        weights["main"]["quality"] = 0.9
    elif invalid == "sub_sum":
        weights["sub"][next(iter(weights["sub"]))] = 0.9
    elif invalid == "unknown":
        weights["sub"]["another-profile-criterion"] = 0.2
    elif invalid == "missing":
        weights["sub"].pop(next(iter(weights["sub"])))
    else:
        weights["id"] = "wrong-scenario"
    before = client.get("/api/projects").json()
    response = create_standard_project(client, weights=weights)
    assert response.status_code == 400, response.text
    assert client.get("/api/projects").json() == before


@pytest.mark.parametrize("profile,revision", [("", 1), ("unknown", 1), ("cgp-01", 99)])
def test_import_requires_valid_profile_and_the_previewed_version(client, profile, revision):
    response = create_standard_project(client, profile, revision=revision)
    assert response.status_code == 400


@pytest.mark.parametrize(
    "requirements",
    [
        [manual(), manual()],
        [manual(title=" ")],
        [manual(text="")],
        [manual(criterion_ids=["missing"])],
        [manual(identifier="ref-forged")],
    ],
)
def test_invalid_manual_requirements_are_rejected_at_creation(client, requirements):
    response = create_standard_project(client, requirements=requirements)
    assert response.status_code == 400, response.text


def test_project_additions_publish_as_new_version_without_changing_old_projects(client):
    project = create_standard_project(client, requirements=[manual()]).json()
    older = create_standard_project(client).json()
    base = f"/api/projects/{project['id']}/matrix"
    preview = client.post(base + "/standard-preview").json()
    assert preview["requirements"] == [manual()]
    assert client.get("/api/matrix/standard").json()["revision"] == 1
    body = {
        "standard_revision": preview["revision"],
        "matrix_revision": project["matrix"]["revision"],
    }
    result = client.post(base + "/standard", json=body)
    assert result.status_code == 200, result.text
    assert result.json()["revision"] == 2
    assert client.post(base + "/standard", json=body).status_code == 400
    assert client.post(base + "/standard-preview").status_code == 400
    assert client.get(f"/api/projects/{older['id']}").json()["matrix"] == older["matrix"]
    assert client.get(f"/api/projects/{project['id']}").json()["matrix"] == project["matrix"]
    fresh = create_standard_project(client).json()
    assert fresh["matrix"]["manual_requirements"] == [manual()]
    assert fresh["matrix"]["standard_snapshot"]["revision"] == 2
    different = create_standard_project(client, "cgp-04").json()
    assert not different["matrix"]["manual_requirements"]
    recovered = MatrixStandardStore(client.app.state.store.directory)
    assert recovered.snapshot().revision == 2
    assert recovered.configuration("cgp-01", 2).manual_requirements[0].id == "manual-example"


def test_new_weighted_criterion_requires_explicit_weights_and_is_inherited(client):
    project = create_standard_project(client).json()
    base = f"/api/projects/{project['id']}/matrix"
    matrix = deepcopy(project["matrix"])
    criterion = deepcopy(matrix["criteria"][0])
    criterion.update(id="custom-service", title="Own criterion", source=[], position="Eigene")
    matrix["criteria"].append(criterion)
    rejected = client.put(base, json=matrix)
    assert rejected.status_code == 400
    weights = matrix["scenarios"][0]
    group = [c for c in matrix["criteria"] if c["group_id"] == criterion["group_id"]]
    weights["mode"] = "direct"
    weights["sub"].update({c["id"]: 1 / len(group) for c in group})
    saved = client.put(base, json=matrix)
    assert saved.status_code == 200, saved.text
    saved_matrix = saved.json()["matrix"]
    preview = client.post(base + "/standard-preview")
    assert preview.status_code == 200, preview.text
    assert [c["id"] for c in preview.json()["criteria"]] == ["custom-service"]
    result = client.post(
        base + "/standard",
        json={"standard_revision": 1, "matrix_revision": saved_matrix["revision"]},
    )
    assert result.status_code == 200, result.text
    fresh = create_standard_project(client).json()["matrix"]
    assert fresh["criteria"][-1]["id"] == "custom-service"
    assert fresh["criteria"][-1]["requirement_ids"] == []
    assert fresh["scenarios"][0]["sub"] == weights["sub"]
    assert fresh["scores"] == [] and "costs" not in fresh


@pytest.mark.parametrize("mutation", ["title", "remove", "snapshot", "mandatory"])
def test_standard_basis_cannot_be_overwritten_or_removed(client, mutation):
    project = create_standard_project(client).json()
    matrix = deepcopy(project["matrix"])
    if mutation == "title":
        matrix["criteria"][0]["title"] = "Different basis"
    elif mutation == "remove":
        matrix["criteria"].pop()
    elif mutation == "snapshot":
        matrix["standard_snapshot"] = None
    else:
        matrix["mandatory"][0]["title"] = "Different obligation"
    assert client.put(f"/api/projects/{project['id']}/matrix", json=matrix).status_code == 400


def test_saved_requirement_edit_invalidates_previous_assessments(client):
    project = create_standard_project(client, requirements=[manual()]).json()
    matrix = deepcopy(project["matrix"])
    matrix["manual_requirements"][0]["text"] = "Remote service within one hour."
    response = client.put(f"/api/projects/{project['id']}/matrix", json=matrix)
    assert response.status_code == 200, response.text
    assert response.json()["matrix"]["revision"] == matrix["revision"] + 1
    assert response.json()["run"]["status"] == "idle"
    assert not response.json()["analysis"]["reference_complete"]


def test_manual_requirements_are_compared_and_survive_resume_without_fabricated_sources(tmp_path):
    async def scenario():
        project = fixture_project(matrix=True)
        project.matrix.manual_requirements = [ManualRequirement(**manual(criterion_ids=["c-takt"]))]
        store, model = ProjectStore(tmp_path), FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        requirement = next(r for r in project.requirements if r.id == "manual-example")
        assert requirement.text == manual()["text"] and not requirement.evidence
        assert requirement.source == "Manuell festgelegte Anforderung"
        assert "manual-example" in project.matrix.criteria[0].requirement_ids
        assert any(r.requirement_id == "manual-example" for r in project.results)
        calls = len(model.calls)
        assert await run_evidence_pipeline(project, model, store)
        assert len(model.calls) == calls
        assert len([r for r in project.requirements if r.id == "manual-example"]) == 1

    asyncio.run(scenario())


def test_profile_switch_keeps_project_requirements_and_drops_obsolete_links(client):
    profile = client.get("/api/matrix/standard").json()["profiles"][0]
    requirement = manual(criterion_ids=[profile["criteria"][0]["id"]])
    project = create_standard_project(client, requirements=[requirement]).json()
    base = f"/api/projects/{project['id']}/matrix"
    preview = client.post(base + "/profile-preview", json={"profile_id": "cgp-04"})
    assert preview.status_code == 200, preview.text
    configuration = preview.json()["configuration"]
    assert configuration["manual_requirements"] == [manual()]
    assert configuration["standard_snapshot"] == project["matrix"]["standard_snapshot"]
    saved = client.put(base, json=configuration)
    assert saved.status_code == 200, saved.text
    assert saved.json()["matrix"]["profile_id"] == "cgp-04"
    assert saved.json()["matrix"]["manual_requirements"] == [manual()]


def test_export_contains_manual_requirements_before_analysis(client):
    project = create_standard_project(client, requirements=[manual()]).json()
    response = client.get(f"/api/projects/{project['id']}/report")
    assert response.status_code == 200, response.text
    book = load_workbook(io.BytesIO(response.content))
    rows = list(book["Manuelle Anforderungen"].values)
    assert rows[1] == (
        "manual-example",
        "Service",
        manual()["text"],
        "Soll",
        None,
        "Projekteigene Anforderung",
    )
    assert any(
        row[2] == "Standardversion" and str(row[4]) == "1" for row in book["Vorlagenquellen"].values
    )
