from app.domain.matrix_models import MandatoryReview
from tests.adapters.inbound.api.test_matrix_api import import_project, seed_evidence


def test_review_of_criterion_that_gained_requirements_is_dropped_not_rejected(client):
    stored = seed_evidence(client, import_project(client))
    criterion = stored.matrix.criteria[0]
    # The criterion was marked as must and reviewed overall before the analysis mapped
    # reference requirements to it (seed_evidence sets its requirement_ids).
    criterion.must = True
    assert criterion.requirement_ids
    supplier = stored.suppliers[0]
    stored.matrix.mandatory_reviews = [
        MandatoryReview(
            supplier_id=supplier.id,
            mandatory_id=criterion.id,
            status="fulfilled",
            rationale="Overall review recorded before the mapping.",
        ),
        MandatoryReview(
            supplier_id=supplier.id,
            mandatory_id=stored.matrix.mandatory[0].id,
            status="fulfilled",
            confirmed=True,
            rationale="Machine safety certificate checked.",
        ),
    ]
    client.app.state.store.save(stored)
    body = stored.matrix.model_dump()
    body["scenarios"][0]["name"] = "Weights after mapping"
    response = client.put(f"/api/projects/{stored.id}/matrix", json=body)
    assert response.status_code == 200, response.text
    matrix = response.json()["matrix"]
    assert matrix["scenarios"][0]["name"] == "Weights after mapping"
    assert [r["mandatory_id"] for r in matrix["mandatory_reviews"]] == [
        stored.matrix.mandatory[0].id
    ]
    assert matrix["mandatory_reviews"][0]["confirmed"]
