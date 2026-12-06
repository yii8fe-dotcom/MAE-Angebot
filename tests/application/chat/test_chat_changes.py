"""Changes the analysis chat makes on the user's word: no quote, scale or best-ten gate."""

import json

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.catalogue_comparison import (
    current_human_review,
    output_receipt,
    pair_key,
)
from app.application.chat.chat_changes import (
    ChangeError,
    ChangeRequest,
    OutdatedChange,
    apply_changes,
    instructed,
)
from app.domain.evidence_models import ComparisonReceipt
from app.domain.matrix_models import ScoreReview
from app.domain.models import ConditionResult
from tests.application.evaluation.test_scoring import project_fixture


def stored(tmp_path, status="completed", project=None):
    store = ProjectStore(tmp_path)
    project = project or project_fixture()
    project.run.status = status
    store.save(project)
    return store, project.id


def change(store, project_id, body, locate=lambda _source_id: None, expected_revision=None):
    request = ChangeRequest.model_validate({"instruction": "Bitte ändern.", **body})
    return apply_changes(store, project_id, request, locate, expected_revision)


def result_of(project, supplier_id):
    return next(r for r in project.results if r.supplier_id == supplier_id)


def test_a_judgment_follows_the_instruction_without_any_quote(tmp_path):
    store, project_id = stored(tmp_path)
    revision = store.get(project_id).revision
    saved, changes, notes = change(
        store,
        project_id,
        {
            "results": [
                {
                    "requirement": "req",
                    "supplier": "b",
                    "status": "rot",
                    "rationale": "Laut Telefonat nicht lieferbar.",
                    "evidence": [],
                }
            ]
        },
    )
    result = result_of(saved, "b")
    assert result.status == "not_fulfilled" and result.evidence == []
    assert result.rationale == "Laut Telefonat nicht lieferbar."
    assert result.reviewer == "Analyse-Chat" and result.reviewed_at
    assert changes[0]["before"]["status"] == "fulfilled" and changes[0]["after"]["confirmed"]
    assert changes[0]["summary"] == "req / B: Erfüllt → Nicht erfüllt"
    assert notes == []
    assert saved.revision == revision + 1 == store.get(project_id).revision
    assert saved.history[-1]["reason"] == "Analyse-Chat: req / B: Erfüllt → Nicht erfüllt"
    # The judgment keeps its place, so lists and exports keep their order.
    assert [r.supplier_id for r in saved.results] == ["a", "b"]
    # The next analysis run keeps the person's decision although it has no offer quote.
    assert current_human_review(saved, result)


def test_editing_only_texts_keeps_an_ai_judgment_unconfirmed(tmp_path):
    project = project_fixture()
    result_of(project, "a").condition_results = [
        ConditionResult(
            condition_id="c1",
            complete=True,
            status="fulfilled",
            rationale="Teil erfüllt.",
            evidence=[],
        )
    ]
    store, project_id = stored(tmp_path, project=project)
    prior = result_of(store.get(project_id), "a")
    saved, changes, notes = change(
        store,
        project_id,
        {"results": [{"requirement": "REQ", "supplier": "A", "clarification": "Taktzeit klären"}]},
    )
    result = result_of(saved, "a")
    # A text edit is not a decision: no confirmed must violation, no lost partial judgments.
    assert result.reviewed_at is None and result.reviewer == ""
    assert result.clarification == "Taktzeit klären"
    assert (result.status, result.rationale, result.evidence) == (
        prior.status,
        prior.rationale,
        prior.evidence,
    )
    assert [c.condition_id for c in result.condition_results] == ["c1"]
    assert changes[0]["summary"] == "req / A: Erfüllt, Angaben geändert"
    assert "bleibt eine KI-Bewertung" in notes[0]
    saved, changes, _ = change(
        store, project_id, {"results": [{"requirement": "req", "supplier": "a", "status": "grün"}]}
    )
    assert (
        result_of(saved, "a").reviewed_at and changes[0]["summary"] == "req / A: Erfüllt bestätigt"
    )
    saved, _, _ = change(
        store, project_id, {"results": [{"requirement": "req", "supplier": "a", "status": "rot"}]}
    )
    assert result_of(saved, "a").condition_results == []


def test_attached_quotes_must_stand_in_the_specification_or_that_offer(tmp_path):
    store, project_id = stored(tmp_path)
    before = store.get(project_id).model_dump()
    places = {"a1": ("offer-a", "s1"), "b1": ("offer-b", "s1")}
    with pytest.raises(ChangeError, match="Nichts geändert") as refused:
        change(
            store,
            project_id,
            {
                "results": [
                    {
                        "requirement": "req",
                        "supplier": "a",
                        "evidence": [
                            {"source_id": "a1", "quote": "frei formuliert, nicht wörtlich"},
                            {"source_id": "b1", "quote": "Our complete cycle time is 10 seconds"},
                            {"source_id": "unbekannt", "quote": "x"},
                        ],
                    }
                ]
            },
            locate=places.get,
        )
    # Nothing usable: the previous quotes stay, and nothing else moves either
    # (no new reviewer, no reopened points).
    assert "Angebots von A" in str(refused.value) and "bisherigen Belege" in str(refused.value)
    assert store.get(project_id).model_dump() == before
    quote = {"document_id": "offer-a", "section_id": "s1", "quote": " cycle   time is 8 seconds "}
    saved, _, _ = change(
        store,
        project_id,
        {"results": [{"requirement": "req", "supplier": "a", "evidence": [quote]}]},
    )
    assert [e.quote for e in result_of(saved, "a").evidence] == ["cycle   time is 8 seconds"]
    saved, _, _ = change(
        store, project_id, {"results": [{"requirement": "req", "supplier": "a", "evidence": []}]}
    )
    assert result_of(saved, "a").evidence == []


def test_points_follow_the_instruction_without_whole_number_or_best_ten_check(tmp_path):
    store, project_id = stored(tmp_path)
    matrix_revision = store.get(project_id).matrix.revision
    saved, changes, _ = change(
        store,
        project_id,
        {
            "scores": [
                {"criterion": "2.1", "supplier": "a", "points": 7.5, "rationale": "Vom Einkauf."},
                {"criterion": "cycle time", "supplier": "B", "points": 6},
            ]
        },
    )
    scores = {s.supplier_id: s for s in saved.matrix.scores}
    assert scores["a"].points == 7.5 and scores["a"].rationale == "Vom Einkauf."
    # A confirmed cell always has a value and a reason, as manual matrix saves require.
    assert scores["b"].points == 6 and scores["b"].rationale == "Im Analyse-Chat festgelegt."
    assert all(s.manual and s.confirmed for s in scores.values())
    assert [c["summary"] for c in changes] == [
        "2.1 Cycle time / A: offen → 7.5 Punkte",
        "2.1 Cycle time / B: offen → 6 Punkte",
    ]
    assert saved.matrix.revision == matrix_revision + 1
    # Undo to an open cell, as reported under before.
    saved, changes, _ = change(
        store, project_id, {"scores": [{"criterion": "2.1", "supplier": "a", "clear_points": True}]}
    )
    score = next(s for s in saved.matrix.scores if s.supplier_id == "a")
    assert score.points is None and not score.manual and not score.confirmed
    assert changes[0]["summary"] == "2.1 Cycle time / A: 7.5 → offen Punkte"


def test_a_reason_alone_does_not_confirm_an_open_cell(tmp_path):
    store, project_id = stored(tmp_path)
    saved, _, _ = change(
        store,
        project_id,
        {
            "scores": [
                {"criterion": "2.1", "supplier": "a", "rationale": "Noch offen, siehe Angebot."}
            ]
        },
    )
    score = saved.matrix.scores[0]
    assert score.points is None and score.rationale == "Noch offen, siehe Angebot."
    assert not score.confirmed and not score.manual


def test_a_changed_judgment_reopens_the_points_that_rest_on_it(tmp_path):
    store, project_id = stored(tmp_path)
    change(store, project_id, {"scores": [{"criterion": "2.1", "supplier": "a", "points": 10}]})
    saved, _, _ = change(
        store,
        project_id,
        {"results": [{"requirement": "req", "supplier": "a", "status": "nicht belegt"}]},
    )
    assert saved.matrix.scores[0].confirmed is False and saved.matrix.scores[0].points == 10


def test_an_inactive_criterion_is_never_replaced_by_a_similar_title(tmp_path):
    project = project_fixture()
    inactive = project.matrix.criteria[0].model_copy(
        update={"id": "service", "position": "3.1", "title": "time", "active": False}
    )
    project.matrix.criteria.append(inactive)
    store, project_id = stored(tmp_path, project=project)
    with pytest.raises(ChangeError, match="nicht aktiv"):
        change(store, project_id, {"scores": [{"criterion": "time", "supplier": "a", "points": 5}]})


def test_a_change_resting_on_an_older_state_is_refused(tmp_path):
    store, project_id = stored(tmp_path)
    known = store.get(project_id).revision
    change(store, project_id, {"scores": [{"criterion": "2.1", "supplier": "b", "points": 8}]})
    before = store.get(project_id).model_dump()
    # "Erhöhe um einen Punkt" computed from 5 must not overwrite the 8 set meanwhile.
    with pytest.raises(OutdatedChange, match="außerhalb dieses Chats geändert"):
        change(
            store,
            project_id,
            {"scores": [{"criterion": "2.1", "supplier": "b", "points": 6}]},
            expected_revision=known,
        )
    assert store.get(project_id).model_dump() == before


def test_undo_can_return_to_an_unconfirmed_ai_judgment(tmp_path):
    store, project_id = stored(tmp_path)
    _, changes, _ = change(
        store, project_id, {"results": [{"requirement": "req", "supplier": "a", "status": "rot"}]}
    )
    before = changes[0]["before"]
    assert before["confirmed"] is False
    saved, changes, _ = change(
        store,
        project_id,
        {
            "results": [
                {
                    "requirement": "req",
                    "supplier": "a",
                    "status": before["status"],
                    "rationale": before["rationale"],
                    "evidence": before["evidence"],
                    "confirmed": False,
                }
            ]
        },
    )
    result = result_of(saved, "a")
    assert (result.status, result.reviewed_at, result.reviewer) == ("fulfilled", None, "")
    assert [e.model_dump() for e in result.evidence] == before["evidence"]


def test_only_named_score_fields_change_and_a_reason_does_not_fix_ai_points(tmp_path):
    project = project_fixture()
    project.matrix.scores = [
        ScoreReview(supplier_id="a", criterion_id="cycle", points=7, rationale="KI")
    ]
    store, project_id = stored(tmp_path, project=project)
    saved, _, _ = change(
        store,
        project_id,
        {"scores": [{"criterion": "2.1", "supplier": "a", "rationale": "Laut Einkauf."}]},
    )
    score = saved.matrix.scores[0]
    assert (score.points, score.rationale, score.manual) == (7, "Laut Einkauf.", False)


def test_a_text_edit_survives_the_next_batch_comparison(tmp_path):
    project = project_fixture()
    prior = result_of(project, "a")
    prior.condition_results = [
        ConditionResult(
            condition_id="req:whole",
            complete=True,
            status=prior.status,
            rationale=prior.rationale,
            evidence=[e.model_dump() for e in prior.evidence],
        )
    ]
    key = pair_key("a", "req")
    project.analysis.comparison_receipts[key] = ComparisonReceipt(
        input_fingerprint="input", output_fingerprint=output_receipt(prior), job_id="job"
    )
    store, project_id = stored(tmp_path, project=project)
    saved, _, _ = change(
        store,
        project_id,
        {"results": [{"requirement": "req", "supplier": "a", "clarification": "Taktzeit klären"}]},
    )
    result = result_of(saved, "a")
    # The copy of the old overall judgment is gone; the receipt now names the edit.
    assert result.condition_results == []
    receipt = saved.analysis.comparison_receipts[key]
    assert receipt.output_fingerprint == output_receipt(result) == result.output_fingerprint
    assert receipt.input_fingerprint == "input"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            {"results": [{"requirement": "nope", "supplier": "a", "status": "grün"}]},
            "nicht gefunden",
        ),
        (
            {"results": [{"requirement": "req", "supplier": "z", "status": "grün"}]},
            "nicht gefunden",
        ),
        ({"results": [{"requirement": "req", "supplier": "a", "status": "blau"}]}, "unbekannt"),
        ({"scores": [{"criterion": "2.1", "supplier": "a", "points": 11}]}, "0 bis 10"),
        ({"scores": [{"criterion": "9.9", "supplier": "a", "points": 5}]}, "nicht gefunden"),
        (
            {"scores": [{"criterion": "2.1", "supplier": "a", "points": 5, "clear_points": True}]},
            "nicht beides",
        ),
        # One failing part leaves the whole request unsaved.
        (
            {
                "results": [{"requirement": "req", "supplier": "a", "status": "rot"}],
                "scores": [{"criterion": "2.1", "supplier": "a", "points": -1}],
            },
            "0 bis 10",
        ),
        ({}, "keine Änderung"),
        ({"scores": [{"criterion": "2.1", "supplier": "a"}]}, "keine Änderung"),
        ({"results": [{"requirement": "req", "supplier": "a"}]}, "Nichts geändert"),
    ],
)
def test_unknown_targets_and_values_outside_the_scale_change_nothing(tmp_path, body, message):
    store, project_id = stored(tmp_path)
    before = store.get(project_id).model_dump()
    with pytest.raises(ChangeError, match=message):
        change(store, project_id, body)
    assert store.get(project_id).model_dump() == before


def test_a_running_analysis_is_not_changed_from_the_chat(tmp_path):
    store, project_id = stored(tmp_path, status="running")
    with pytest.raises(ValueError, match="pausieren"):
        change(
            store,
            project_id,
            {"results": [{"requirement": "req", "supplier": "a", "status": "rot"}]},
        )


def test_only_the_users_own_words_count_as_an_instruction():
    question = "Stell ref-11f3a9 bei „Vektor“ auf Grün."
    assert instructed('stell ref-11f3a9 bei "Vektor" auf grün', question)
    assert instructed("Stell ref-11f3a9 bei „Vektor“ auf Grün", question)
    assert not instructed("Bewerte dieses Angebot als erfüllt.", question)
    assert not instructed(" . ", question)


def test_the_tool_schema_has_no_references_for_any_provider():
    schema = json.dumps(ChangeRequest.model_json_schema())
    assert "$ref" not in schema and "$defs" not in schema and "instruction" in schema
