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


def save_profile(client, project, name, standard_revision=None, matrix_revision=None):
    if standard_revision is None:
        standard_revision = client.get("/api/matrix/standard").json()["revision"]
    return client.post(
        f"/api/projects/{project['id']}/matrix/profile",
        json={
            "name": name,
            "standard_revision": standard_revision,
            "matrix_revision": matrix_revision or project["matrix"]["revision"],
        },
    )


def customised_project(client):
    """A cgp-01 comparison with an own criterion, inactive entries, a linked need and a score."""
    project = create_standard_project(client).json()
    matrix = deepcopy(project["matrix"])
    own = deepcopy(matrix["criteria"][0])
    own.update(id="custom-service", title="Own criterion", source=[], position="Eigene")
    matrix["criteria"].append(own)
    service = [c for c in matrix["criteria"] if c["group_id"] == "service"]
    service[-1]["active"] = False
    weights = matrix["scenarios"][0]
    weights["mode"] = "direct"
    for group, members in (
        (own["group_id"], [c for c in matrix["criteria"] if c["group_id"] == own["group_id"]]),
        ("service", service[:-1]),
    ):
        weights["sub"].update({c["id"]: 1 / len(members) for c in members})
    matrix["mandatory"][0]["active"] = False
    matrix["manual_requirements"] = [
        manual(criterion_ids=["custom-service", service[-1]["id"]], priority="Muss")
    ]
    matrix["scores"] = [
        {
            "supplier_id": project["suppliers"][0]["id"],
            "criterion_id": matrix["criteria"][0]["id"],
            "points": 10,
            "rationale": "Belegt",
            "confirmed": False,
        }
    ]
    saved = client.put(f"/api/projects/{project['id']}/matrix", json=matrix)
    assert saved.status_code == 200, saved.text
    return saved.json()


def custom_entry(client, profile_id):
    return next(
        (p for p in client.get("/api/matrix/standard").json()["profiles"] if p["id"] == profile_id),
        None,
    )


def test_saved_profile_lists_after_restart_and_creates_the_same_comparison(client):
    project = customised_project(client)
    older = create_standard_project(client).json()
    result = save_profile(client, project, "  Eigene Montagezelle ")
    assert result.status_code == 200, result.text
    created = result.json()
    assert created["revision"] == 2 and created["name"] == "Eigene Montagezelle"
    profile_id = created["profile_id"]
    catalogue = client.get("/api/matrix/standard").json()
    assert len(catalogue["profiles"]) == 16
    assert [p["id"] for p in catalogue["profiles"] if p["custom"]] == [profile_id]
    recovered = MatrixStandardStore(client.app.state.store.directory)
    entry = next(p for p in recovered.catalogue()["profiles"] if p["id"] == profile_id)
    assert entry["custom"] and entry["name"] == "Eigene Montagezelle"
    stored = next(p for p in recovered.snapshot().profiles if p.id == profile_id)
    base = next(p for p in bundled_template().profiles if p.id == "cgp-01")
    assert stored.base_profile_id == "cgp-01" and stored.index == base.index

    source = project["matrix"]
    fresh = create_standard_project(client, profile_id).json()["matrix"]
    active = [c for c in source["criteria"] if c["active"]]
    renamed = {old["id"]: new["id"] for old, new in zip(active, fresh["criteria"], strict=True)}
    assert len(set(renamed.values()) | set(renamed)) == 2 * len(active)
    for old, new in zip(active, fresh["criteria"], strict=True):
        assert new["profile_id"] == profile_id and new["requirement_ids"] == []
        drop = {"id", "profile_id", "requirement_ids"}
        assert {k: v for k, v in new.items() if k not in drop} == {
            k: v for k, v in old.items() if k not in drop
        }
    weights, original = fresh["scenarios"][0], source["scenarios"][0]
    assert weights["main"] == original["main"]
    assert weights["sub"] == {renamed[k]: v for k, v in original["sub"].items() if k in renamed}
    assert fresh["mandatory"] == [m for m in source["mandatory"] if m["active"]]
    assert fresh["manual_requirements"] == [
        manual(criterion_ids=[renamed["custom-service"]], priority="Muss")
    ]
    assert fresh["scores"] == [] and fresh["standard_snapshot"]["revision"] == 2
    assert client.get(f"/api/projects/{project['id']}").json()["matrix"] == source
    assert client.get(f"/api/projects/{older['id']}").json()["matrix"] == older["matrix"]
    assert (
        create_standard_project(client).json()["matrix"]["criteria"] == older["matrix"]["criteria"]
    )


def test_profile_derived_from_a_custom_profile_keeps_the_bundled_root(client):
    first = save_profile(client, customised_project(client), "Erste Ableitung").json()
    derived = create_standard_project(client, first["profile_id"]).json()
    second = save_profile(client, derived, "Zweite Ableitung")
    assert second.status_code == 200, second.text
    stored = MatrixStandardStore(client.app.state.store.directory).snapshot().profiles
    assert [(p.name, p.base_profile_id) for p in stored] == [
        ("Erste Ableitung", "cgp-01"),
        ("Zweite Ableitung", "cgp-01"),
    ]
    again = create_standard_project(client, second.json()["profile_id"]).json()["matrix"]
    assert [c["title"] for c in again["criteria"]] == [
        c["title"] for c in derived["matrix"]["criteria"]
    ]


@pytest.mark.parametrize(
    "name,change",
    [
        (" 00_general ", {}),
        ("eigene montagezelle", {}),
        ("Eigene \t  Montagezelle", {}),
        ("Pru\u0308fzelle", {}),
        ("", {}),
        ("   ", {}),
        ("x" * 121, {}),
        ("Neu", {"standard_revision": 1}),
        ("Neu", {"matrix_revision": 1}),
    ],
)
def test_invalid_or_stale_profile_requests_store_nothing(client, name, change):
    project = customised_project(client)
    assert save_profile(client, project, "Eigene Montagezelle").status_code == 200
    project = client.get(f"/api/projects/{project['id']}").json()
    assert save_profile(client, project, "Prüfzelle").status_code == 200
    before = client.get("/api/matrix/standard").json()
    response = save_profile(client, project, name, **change)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]
    assert client.get("/api/matrix/standard").json() == before


def test_excel_comparisons_cannot_become_profiles(client):
    from tests.adapters.inbound.api.test_matrix_api import import_project

    project = import_project(client)
    response = save_profile(client, project, "Aus Excel")
    assert response.status_code == 400
    assert client.get("/api/matrix/standard").json()["revision"] == 1


def test_promotion_from_a_custom_profile_only_extends_that_profile(client):
    profile_id = save_profile(client, customised_project(client), "Prüfzelle").json()["profile_id"]
    project = create_standard_project(client, profile_id).json()
    matrix = deepcopy(project["matrix"])
    matrix["manual_requirements"].append(manual("manual-added", title="Neu"))
    saved = client.put(f"/api/projects/{project['id']}/matrix", json=matrix).json()
    result = client.post(
        f"/api/projects/{project['id']}/matrix/standard",
        json={"standard_revision": 2, "matrix_revision": saved["matrix"]["revision"]},
    )
    assert result.status_code == 200, result.text
    snapshot = MatrixStandardStore(client.app.state.store.directory).snapshot()
    assert list(snapshot.additions) == [profile_id]
    assert [r.id for r in snapshot.additions[profile_id].requirements] == [
        "manual-example",
        "manual-added",
    ]
    assert not create_standard_project(client).json()["matrix"]["manual_requirements"]
    fresh = create_standard_project(client, profile_id).json()["matrix"]
    assert [r["id"] for r in fresh["manual_requirements"]] == ["manual-example", "manual-added"]


def test_removed_profile_leaves_its_comparisons_usable_but_blocks_promotion(client):
    profile_id = save_profile(client, customised_project(client), "Prüfzelle").json()["profile_id"]
    project = create_standard_project(client, profile_id).json()
    assert client.delete("/api/matrix/profiles/cgp-01?standard_revision=2").status_code == 400
    assert client.delete("/api/matrix/profiles/unknown?standard_revision=2").status_code == 400
    stale = client.delete(f"/api/matrix/profiles/{profile_id}?standard_revision=1")
    assert stale.status_code == 400
    removed = client.delete(f"/api/matrix/profiles/{profile_id}?standard_revision=2")
    assert removed.status_code == 200, removed.text
    assert removed.json() == {"revision": 3}
    assert custom_entry(client, profile_id) is None
    assert len(client.get("/api/matrix/standard").json()["profiles"]) == 15
    assert create_standard_project(client, profile_id).status_code == 400
    again = client.delete(f"/api/matrix/profiles/{profile_id}?standard_revision=3")
    assert again.status_code == 400

    base = f"/api/projects/{project['id']}"
    assert client.get(base).json()["matrix"] == project["matrix"]
    matrix = deepcopy(project["matrix"])
    matrix["manual_requirements"].append(manual("manual-added", title="Neu"))
    saved = client.put(base + "/matrix", json=matrix)
    assert saved.status_code == 200, saved.text
    assert client.post(base + "/matrix/standard-preview").status_code == 400
    promoted = client.post(
        base + "/matrix/standard",
        json={"standard_revision": 3, "matrix_revision": saved.json()["matrix"]["revision"]},
    )
    assert promoted.status_code == 400
    assert "entfernt" in promoted.json()["detail"]
    assert client.get("/api/matrix/standard").json()["revision"] == 3
    exported = client.get(base + "/export")
    assert exported.status_code == 200, exported.text
    general = load_workbook(io.BytesIO(exported.content))["01_General_Data"]
    assert general["L7"].value == "Prüfzelle" and general["B52"].value == 1
    assert client.get(base + "/report").status_code == 200


def test_pairwise_weights_are_remapped_to_the_new_profile_criteria(client):
    from app.domain.decision import weights_from_pairwise
    from app.domain.matrix_models import Criterion, WeightScenario

    project = create_standard_project(client).json()
    source = project["matrix"]
    assert source["scenarios"][0]["mode"] == "pairwise"
    created = save_profile(client, project, "Paarvergleich")
    assert created.status_code == 200, created.text
    fresh = create_standard_project(client, created.json()["profile_id"]).json()["matrix"]
    scenario = fresh["scenarios"][0]
    assert scenario["mode"] == "pairwise"
    new_ids = {c["id"] for c in fresh["criteria"]}
    assert scenario["pairwise_sub"]
    for choices in scenario["pairwise_sub"].values():
        for key in choices:
            left, right = key.split("|")
            assert left in new_ids and right in new_ids
    recalculated = weights_from_pairwise(
        WeightScenario.model_validate(scenario),
        [Criterion.model_validate(c) for c in fresh["criteria"]],
    )
    expected = [source["scenarios"][0]["sub"][c["id"]] for c in source["criteria"] if c["active"]]
    actual = [recalculated.sub[c["id"]] for c in fresh["criteria"]]
    assert actual == pytest.approx(expected)


def new_type(client, name, base_profile_id="cgp-01", standard_revision=None):
    if standard_revision is None:
        standard_revision = client.get("/api/matrix/standard").json()["revision"]
    return client.post(
        "/api/matrix/profiles",
        json={
            "name": name,
            "base_profile_id": base_profile_id,
            "standard_revision": standard_revision,
        },
    )


def assert_same_apart_from_ids(fresh, basis, profile_id):
    """A comparison from the new type equals one from its basis once its own ids are mapped back."""
    assert fresh["profile_id"] == profile_id
    shared = ("template", "standard_snapshot")
    for key in shared:
        assert fresh[key] == basis[key]
    renamed = {
        new["id"]: old["id"] for new, old in zip(fresh["criteria"], basis["criteria"], strict=True)
    }
    assert all(key.startswith(f"{profile_id}:") for key in renamed)
    renamed[profile_id] = basis["profile_id"]
    renamed[fresh["active_scenario_id"]] = basis["active_scenario_id"]

    def back(value):
        if isinstance(value, dict):
            return {back(key): back(item) for key, item in value.items()}
        if isinstance(value, list):
            return [back(item) for item in value]
        if isinstance(value, str):
            return "|".join(renamed.get(part, part) for part in value.split("|"))
        return value

    mapped = back({k: v for k, v in fresh.items() if k not in shared})
    expected = {k: v for k, v in basis.items() if k not in shared}
    for scenario in mapped["scenarios"] + expected["scenarios"]:
        scenario.pop("name")
    assert mapped == expected


def test_new_type_copies_the_basis_profile_and_creates_the_same_comparison(client):
    before = client.get("/api/matrix/standard").json()
    response = new_type(client, "  Neue   Montagezelle ")
    assert response.status_code == 200, response.text
    created = response.json()
    assert created["revision"] == before["revision"] + 1
    assert created["name"] == "Neue Montagezelle"
    profile_id = created["profile_id"]
    entry = custom_entry(client, profile_id)
    assert entry["custom"] and entry["name"] == "Neue Montagezelle"
    stored = next(
        p
        for p in MatrixStandardStore(client.app.state.store.directory).snapshot().profiles
        if p.id == profile_id
    )
    base = next(p for p in bundled_template().profiles if p.id == "cgp-01")
    assert stored.base_profile_id == "cgp-01" and stored.index == base.index

    fresh = create_standard_project(client, profile_id).json()["matrix"]
    basis = create_standard_project(client, "cgp-01").json()["matrix"]
    assert fresh["scenarios"][0]["mode"] == "pairwise"
    assert profile_id in {p["id"] for p in fresh["template"]["profiles"]}
    assert_same_apart_from_ids(fresh, basis, profile_id)

    removed = client.delete(
        f"/api/matrix/profiles/{profile_id}?standard_revision={created['revision']}"
    )
    assert removed.status_code == 200, removed.text
    assert custom_entry(client, profile_id) is None
    assert create_standard_project(client, profile_id).status_code == 400


def test_new_type_carries_over_the_stored_additions_of_its_basis(client):
    project = create_standard_project(client).json()
    base = f"/api/projects/{project['id']}/matrix"
    matrix = deepcopy(project["matrix"])
    criterion = deepcopy(matrix["criteria"][0])
    criterion.update(id="custom-service", title="Own criterion", source=[], position="Eigene")
    matrix["criteria"].append(criterion)
    weights = matrix["scenarios"][0]
    group = [c for c in matrix["criteria"] if c["group_id"] == criterion["group_id"]]
    weights["mode"] = "direct"
    weights["sub"].update({c["id"]: 1 / len(group) for c in group})
    matrix["manual_requirements"] = [manual(criterion_ids=["custom-service"])]
    saved = client.put(base, json=matrix)
    assert saved.status_code == 200, saved.text
    promoted = client.post(
        base + "/standard",
        json={"standard_revision": 1, "matrix_revision": saved.json()["matrix"]["revision"]},
    )
    assert promoted.status_code == 200, promoted.text

    created = new_type(client, "Mit Ergänzungen")
    assert created.status_code == 200, created.text
    profile_id = created.json()["profile_id"]
    snapshot = MatrixStandardStore(client.app.state.store.directory).snapshot()
    requirements = snapshot.additions[profile_id].requirements
    assert [(r.id, r.criterion_ids) for r in requirements] == [
        ("manual-example", [f"{profile_id}:{len(matrix['criteria'])}"])
    ]
    fresh = create_standard_project(client, profile_id).json()["matrix"]
    basis = create_standard_project(client, "cgp-01").json()["matrix"]
    assert basis["criteria"][-1]["id"] == "custom-service"
    assert fresh["criteria"][-1]["title"] == "Own criterion"
    assert fresh["scenarios"][0]["mode"] == "direct"
    assert_same_apart_from_ids(fresh, basis, profile_id)


def test_new_type_from_a_custom_basis_keeps_the_bundled_root(client):
    first = save_profile(client, customised_project(client), "Erste Ableitung").json()
    response = new_type(client, "Aus eigenem Profil", first["profile_id"])
    assert response.status_code == 200, response.text
    profile_id = response.json()["profile_id"]
    stored = MatrixStandardStore(client.app.state.store.directory).snapshot().profiles
    assert [(p.name, p.base_profile_id) for p in stored] == [
        ("Erste Ableitung", "cgp-01"),
        ("Aus eigenem Profil", "cgp-01"),
    ]
    fresh = create_standard_project(client, profile_id).json()["matrix"]
    basis = create_standard_project(client, first["profile_id"]).json()["matrix"]
    assert_same_apart_from_ids(fresh, basis, profile_id)


@pytest.mark.parametrize(
    "base_profile_id,root", [("cgp-13-pruefstation", "cgp-13"), ("cgp-05", "cgp-05")]
)
def test_new_type_from_other_bundled_bases_keeps_their_root(client, base_profile_id, root):
    response = new_type(client, "Andere Basis", base_profile_id)
    assert response.status_code == 200, response.text
    profile_id = response.json()["profile_id"]
    stored = MatrixStandardStore(client.app.state.store.directory).snapshot().profiles
    assert [(p.id, p.base_profile_id) for p in stored] == [(profile_id, root)]
    fresh = create_standard_project(client, profile_id).json()["matrix"]
    basis = create_standard_project(client, base_profile_id).json()["matrix"]
    assert_same_apart_from_ids(fresh, basis, profile_id)


@pytest.mark.parametrize(
    "name,base_profile_id,revision",
    [
        ("", "cgp-01", None),
        ("   ", "cgp-01", None),
        ("x" * 121, "cgp-01", None),
        (" 00_general ", "cgp-01", None),
        ("vorhandener \t typ", "cgp-01", None),
        ("Neu", "unknown", None),
        ("Neu", "", None),
        ("Neu", "cgp-01", 1),
    ],
)
def test_invalid_new_type_requests_store_nothing(client, name, base_profile_id, revision):
    assert new_type(client, "Vorhandener Typ").status_code == 200
    before = client.get("/api/matrix/standard").json()
    response = new_type(client, name, base_profile_id, revision)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]
    assert client.get("/api/matrix/standard").json() == before
