from copy import deepcopy

from app.domain.scoring_defaults import DEFAULT_RUBRIC_VERSION, DEFAULT_SCORING_RUBRIC
from tests.adapters.inbound.api.test_matrix_api import import_project, seed_evidence


def test_default_rubric_preview_does_not_modify_project_or_scores(client):
    project = import_project(client)
    stored = seed_evidence(client, project)
    before = stored.model_dump(mode="json")

    response = client.get("/api/matrix/default-rubric")

    assert response.status_code == 200
    assert response.json() == {
        "rubric": DEFAULT_SCORING_RUBRIC,
        "version": DEFAULT_RUBRIC_VERSION,
    }
    assert client.app.state.store.get(project["id"]).model_dump(mode="json") == before


def test_editing_default_clears_origin_and_confirmation_but_preserves_evidence(client):
    project = import_project(client)
    stored = seed_evidence(client, project)
    before = stored.model_dump(mode="json")
    matrix = deepcopy(before["matrix"])
    criterion = matrix["criteria"][0]
    assert criterion["rubric_default_version"] == DEFAULT_RUBRIC_VERSION
    criterion["rubric"] = "Compare documented service availability under equal conditions."
    # Old clients may submit the previous provenance marker after changing the text.
    response = client.put(f"/api/projects/{project['id']}/matrix", json=matrix)

    assert response.status_code == 200, response.text
    updated = client.app.state.store.get(project["id"]).model_dump(mode="json")
    assert updated["matrix"]["criteria"][0]["rubric"] == criterion["rubric"]
    assert updated["matrix"]["criteria"][0]["rubric_default_version"] is None
    assert not any(score["confirmed"] for score in updated["matrix"]["scores"])
    for field in ("requirements", "results", "documents", "suppliers", "analysis"):
        assert updated[field] == before[field]
    for field in ("template", "scenarios", "mandatory_reviews", "standard_snapshot"):
        assert updated["matrix"][field] == before["matrix"][field]


def test_saving_intentionally_empty_rule_does_not_refill_it(client):
    project = import_project(client)
    matrix = deepcopy(project["matrix"])
    matrix["criteria"][0]["rubric"] = ""
    response = client.put(f"/api/projects/{project['id']}/matrix", json=matrix)
    assert response.status_code == 200, response.text
    saved = response.json()["matrix"]["criteria"][0]
    assert saved["rubric"] == ""
    assert saved["rubric_default_version"] is None
