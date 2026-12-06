"""Customer template rule: whole points 0-10, the best solution of every criterion gets 10."""

import asyncio

import pytest

from app.application.evaluation.scoring import propose_scores
from app.domain.matrix_models import ScoreReview
from app.domain.scoring_defaults import DEFAULT_SCORING_RUBRIC
from tests.adapters.inbound.api.test_matrix_api import import_project, seed_evidence
from tests.application.evaluation.test_scoring import Client, Store, project_fixture


@pytest.mark.parametrize("best", [8, 10])
def test_fully_fixed_scores_preserved_and_missing_ten_warned_once(best):
    project, client = project_fixture(), Client()
    criterion = project.matrix.criteria[0]
    criterion.rubric = DEFAULT_SCORING_RUBRIC
    project.matrix.scores = [
        ScoreReview(supplier_id="a", criterion_id=criterion.id, points=best, confirmed=True),
        ScoreReview(supplier_id="b", criterion_id=criterion.id, points=7, manual=True),
    ]
    for _ in range(2):
        project.analysis.stages.clear()
        assert asyncio.run(propose_scores(project, client, Store()))
    assert client.calls == []
    a, b = project.matrix.scores
    assert a.confirmed and a.points == best and b.manual and b.points == 7
    for score in (a, b):
        assert sum(w.startswith("Keine 10 in diesem Kriterium") for w in score.warnings) == (
            best < 10
        )


def scored_project(client, points=(10, 7)):
    stored = seed_evidence(client, import_project(client))
    criterion = stored.matrix.criteria[0]
    stored.matrix.scores = [
        ScoreReview(
            supplier_id=supplier.id,
            criterion_id=criterion.id,
            points=value,
            rationale="Analyse",
        )
        for supplier, value in zip(stored.suppliers, points, strict=False)
    ]
    client.app.state.store.save(stored)
    return stored, criterion


def save(client, stored, body):
    return client.put(f"/api/projects/{stored.id}/matrix", json=body)


def test_lowering_the_only_ten_is_rejected_with_a_clear_message(client):
    stored, criterion = scored_project(client)
    body = stored.matrix.model_dump()
    body["scores"][0]["points"] = 8
    response = save(client, stored, body)
    assert response.status_code == 400
    assert "Mindestens ein Lieferant muss 10 Punkte erhalten" in response.text
    assert criterion.position in response.text


def test_moving_the_ten_to_another_supplier_is_accepted(client):
    stored, _ = scored_project(client)
    body = stored.matrix.model_dump()
    body["scores"][0]["points"] = 8
    body["scores"][1]["points"] = 10
    response = save(client, stored, body)
    assert response.status_code == 200, response.text


def test_changed_points_must_be_whole_numbers(client):
    stored, _ = scored_project(client)
    body = stored.matrix.model_dump()
    body["scores"][1]["points"] = 7.5
    response = save(client, stored, body)
    assert response.status_code == 400
    assert "ganze Zahl" in response.text


def test_older_rows_without_a_ten_never_block_unrelated_edits(client):
    stored, _ = scored_project(client, points=(8, 7))
    body = stored.matrix.model_dump()
    body["scenarios"][0]["name"] = "Neue Gewichtung"
    response = save(client, stored, body)
    assert response.status_code == 200, response.text


def test_supplier_notes_are_saved_and_reach_scoring_input(client):
    stored, _ = scored_project(client)
    supplier = stored.suppliers[1]
    response = client.put(
        f"/api/projects/{stored.id}/suppliers/{supplier.id}/notes",
        json={"revision": stored.revision, "internal_notes": "  LEB 2025: 92 %  "},
    )
    assert response.status_code == 200, response.text
    project = response.json()
    saved = next(s for s in project["suppliers"] if s["id"] == supplier.id)
    assert saved["internal_notes"] == "LEB 2025: 92 %"
    assert project["revision"] == stored.revision + 1
    stale = client.put(
        f"/api/projects/{stored.id}/suppliers/{supplier.id}/notes",
        json={"revision": stored.revision, "internal_notes": "x"},
    )
    assert stale.status_code == 400
    unknown = client.put(
        f"/api/projects/{stored.id}/suppliers/unknown/notes",
        json={"revision": project["revision"], "internal_notes": "x"},
    )
    assert unknown.status_code == 400
