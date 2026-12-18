"""Outdated points after note changes, start preview and protected manual corrections."""

import asyncio

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.evaluation.scoring import propose_scores
from app.application.workflow.engine import Engine, start_impact
from app.application.workflow.project_changes import invalidate
from app.domain.decision import calculate_decision
from app.domain.matrix_models import ScoreReview
from app.domain.models import StartRequest
from tests.application.evaluation.test_scoring import Client, Store, project_fixture
from tests.domain.test_best_ten_rule import scored_project


def test_changed_supplier_notes_mark_points_outdated_until_scoring_runs(client):
    stored, _ = scored_project(client)
    supplier = stored.suppliers[1]
    response = client.put(
        f"/api/projects/{stored.id}/suppliers/{supplier.id}/notes",
        json={"revision": stored.revision, "internal_notes": "LEB 2025: 92 %"},
    )
    assert response.status_code == 200, response.text
    outdated = response.json()["analysis"]["scores_outdated"]
    assert outdated == [f"Interne Lieferanteninformationen zu {supplier.name} geändert"]
    decision = client.get(f"/api/projects/{stored.id}/decision").json()
    assert not decision["complete"]
    assert decision["scores_outdated"] == outdated
    assert any(w.startswith("Punkte veraltet") for w in decision["warnings"])


def test_completed_scoring_clears_outdated_points():
    project, client = project_fixture(), Client()
    project.analysis.scores_outdated = ["Interne Lieferanteninformationen zu B geändert"]
    assert asyncio.run(propose_scores(project, client, Store()))
    assert project.analysis.scores_outdated == []


def test_outdated_points_keep_the_decision_provisional():
    from tests.domain.test_decision import configuration, populate

    matrix = configuration()
    suppliers = populate(matrix)
    assert calculate_decision(matrix, suppliers, [], []).complete
    outdated = calculate_decision(matrix, suppliers, [], [], scores_outdated=["Notiz geändert"])
    assert not outdated.complete and all(r.provisional for r in outdated.rows)
    assert any(w.startswith("Punkte veraltet: Notiz geändert") for w in outdated.warnings)


def copilot_request(**changes):
    values = {"mode": "copilot", "model": "test-model", "consent": True} | changes
    return StartRequest(**values)


def test_start_preview_counts_kept_and_reassessed_work_without_changing_anything():
    project = project_fixture()
    project.run.mode = "copilot"
    project.run.model = "test-model"
    project.run.reader_model = "test-model"
    request = copilot_request(analysis_mode=project.run.analysis_mode)
    for key in ("comparison_policy", "comparison_batch_size", "comparison_session_limit"):
        setattr(project.run, key, getattr(request, key))
    project.run.requested_input_tokens = request.job_input_tokens
    project.run.requested_output_tokens = request.output_tokens
    project.run.budget_strategy = request.budget_strategy
    before = project.model_dump()

    same = start_impact(project, request)
    assert not same["settings_changed"]
    assert same["results_kept"] == len(project.results) == 2
    assert same["pending_pairs"] == 0

    other = start_impact(project, copilot_request(model="other-model"))
    assert other["settings_changed"]
    assert other["results_kept"] == 0 and other["results_reset"] == 2
    assert other["pending_pairs"] == 2
    assert project.model_dump() == before


def own_scoring_model(project, name="points-model", context=200_000):
    run = project.run
    run.scoring_model, run.scoring_reasoning_effort = name, "high"
    run.scoring_context_tokens = run.scoring_provider_input_tokens = context
    run.scoring_input_tokens, run.scoring_output_tokens = context - 8193, 32_000


def test_only_the_points_use_their_own_model():
    class RecordingClient(Client):
        async def run_structured_task(self, kind, payload, schema, model):
            used.append((kind, model))
            return await super().run_structured_task(kind, payload, schema, model)

    used = []
    project, client = project_fixture(), RecordingClient()
    evaluation = project.run.model
    asyncio.run(propose_scores(project, client, Store()))
    own_scoring_model(project)
    asyncio.run(propose_scores(project, client, Store()))
    assert used == [("criterion_scoring", evaluation), ("criterion_scoring", "points-model")]
    jobs = [j for j in project.analysis.jobs.values() if j.kind == "criterion_scoring"]
    assert {(j.model, j.reasoning_effort) for j in jobs} == {
        (evaluation, None),
        ("points-model", "high"),
    }
    assert StructuredTaskRunner(project, client, Store()).model == evaluation


def test_the_scoring_model_uses_its_own_full_input_limit():
    project = project_fixture()
    own_scoring_model(project, context=900_000)
    runner = StructuredTaskRunner(project, Client(), Store(), role="scoring")
    assert runner.budget_for("criterion_scoring").input_tokens == 900_000 - 8193
    assert runner.budget_for("criterion_scoring").output_tokens == 32_000


def test_a_new_scoring_model_keeps_findings_and_points_fixed_by_a_person(tmp_path, monkeypatch):
    async def pause(self, current):
        current.run.status = "paused"
        self.store.save(current)

    monkeypatch.setattr(Engine, "_run", pause)

    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        project.run.mode, project.run.model = "copilot", "test-model"
        project.run.reader_model = "test-model"
        project.run.analysis_mode = "targeted"
        project.matrix.scores = [
            ScoreReview(
                supplier_id="a", criterion_id="cycle", points=8, manual=True, confirmed=True
            )
        ]
        store.save(project)
        same = copilot_request(analysis_mode="targeted", scoring_model="test-model")
        assert not start_impact(project, same)["scoring_changed"]
        request = copilot_request(analysis_mode="targeted", scoring_model="points-model")
        impact = start_impact(project, request)
        assert impact["scoring_changed"] and not impact["settings_changed"]
        matrix_revision = project.matrix.revision
        engine = Engine(store)
        engine.start(project, request)
        await engine.tasks[project.id]
        [score] = project.matrix.scores
        assert score.manual and score.confirmed and len(project.results) == 2
        assert project.matrix.revision == matrix_revision
        # The points of the former model stay available in the history.
        assert len(store.revisions(project.id)) == 1
        assert not start_impact(project, request)["scoring_changed"]

    asyncio.run(scenario())


def test_manual_correction_is_kept_and_calibrates_new_points():
    project, client = project_fixture(), Client()
    project.matrix.scores = [
        ScoreReview(supplier_id="a", criterion_id="cycle", points=8, rationale="", manual=True)
    ]
    client.response["scores"][0]["points"] = 8
    client.response["scores"][1]["points"] = 10
    assert asyncio.run(propose_scores(project, client, Store()))
    supplier_a = next(s for s in client.calls[0][1]["suppliers"] if s["supplier_id"] == "a")
    assert supplier_a["fixed_points"] == 8
    a, b = project.matrix.scores
    assert (a.points, a.manual) == (8, True) and (b.points, b.manual) == (10, False)


def test_document_changes_release_manual_corrections_for_the_new_cohort():
    project = project_fixture()
    project.matrix.scores = [
        ScoreReview(supplier_id="a", criterion_id="cycle", points=8, manual=True, confirmed=True)
    ]
    invalidate(project, {"a"})
    assert not project.matrix.scores[0].manual and not project.matrix.scores[0].confirmed
    assert project.matrix.scores[0].points == 8
