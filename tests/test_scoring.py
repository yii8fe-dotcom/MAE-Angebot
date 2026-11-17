import asyncio
from copy import deepcopy

import pytest

from app.copilot_models import resolve_budgets
from app.matrix_models import (
    Criterion,
    MaterialProfile,
    MatrixConfiguration,
    MatrixTemplate,
    ScoreReview,
    WeightScenario,
)
from app.models import Document, Evidence, Project, Requirement, Result, Section, Supplier
from app.scoring import propose_scores


def test_missing_atomic_condition_is_marked_without_blocking_a_numeric_proposal():
    from app.evidence_models import ConditionResult
    from app.scoring import PointResponse, _payload, _validate_proposals

    project = project_fixture()
    project.results[0].condition_results = [
        ConditionResult(
            complete=True,
            condition_id="req:c2",
            status="not_evidenced",
            rationale="Loading duration has not been evidenced.",
            evidence=[],
        )
    ]
    payload = _payload(project, project.matrix.criteria[0])
    assert "scoring_ready" not in payload["suppliers"][0]
    assert any("req:c2" in gap for gap in payload["suppliers"][0]["data_gaps"])
    _validate_proposals(PointResponse.model_validate(Client().response), payload)
    client = Client()
    client.response["scores"][0]["warnings"] = ["Ladezeit muss noch bestätigt werden."]
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    score = next(s for s in project.matrix.scores if s.supplier_id == "a")
    assert score.points == 10 and not score.confirmed
    assert any("req:c2" in gap for gap in score.warnings)
    assert "Ladezeit muss noch bestätigt werden." in score.warnings


class Store:
    def __init__(self):
        self.saves = 0

    def save(self, project):
        self.saves += 1


class Client:
    def __init__(self, response=None):
        self.calls = []
        self.response = response or {
            "complete": True,
            "scores": [
                {
                    "supplier_id": "a",
                    "points": 10,
                    "rationale": "Angebot A deckt die Rubrik am besten ab.",
                },
                {
                    "supplier_id": "b",
                    "points": 7,
                    "rationale": "Angebot B hat den belegten relativen Nachteil.",
                },
            ],
        }

    async def run_structured_task(self, kind, payload, schema, model):
        self.calls.append((kind, deepcopy(payload)))
        return self.response


def project_fixture():
    criterion = Criterion(
        id="cycle",
        profile_id="p",
        position="2.1",
        group_id="performance",
        title="Cycle time",
        explanation="Compare identical operating conditions",
        rubric="Relative cycle time: best 10, slower solution according to documented delta.",
        requirement_ids=["req"],
    )
    weights = WeightScenario(
        main={"quality": 0.25, "performance": 0.25, "service": 0.25, "supplier": 0.25},
        sub={"cycle": 1},
    )
    template = MatrixTemplate(
        id="t",
        filename="matrix.xlsx",
        sha256="a" * 64,
        profiles=[MaterialProfile(id="p", name="p", index=1, criteria=[criterion])],
        selected_profile_id="p",
        current_criteria=[criterion],
        initial_weights=weights,
        mandatory=[],
    )
    matrix = MatrixConfiguration(
        template=template,
        profile_id="p",
        criteria=[criterion],
        scenarios=[weights],
        active_scenario_id=weights.id,
    )
    texts = {
        "ref": "Cycle time must include loading and unloading and be at most 10 seconds.",
        "offer-a": "Our complete cycle time is 8 seconds including loading and unloading.",
        "offer-b": "Our complete cycle time is 10 seconds including loading and unloading.",
    }
    documents = [
        Document(
            id=key,
            name=key,
            kind="reference" if key == "ref" else "offer",
            sections=[Section(id="s1", label="Page 1", text=text)],
            sha256=key,
            size=len(text),
        )
        for key, text in texts.items()
    ]
    requirement = Requirement(
        id="req",
        title="Complete cycle",
        text=texts["ref"],
        source="ref/s1",
        criterion_ids=["cycle"],
        priority="Soll",
        evidence=[Evidence(document_id="ref", section_id="s1", quote=texts["ref"])],
    )
    suppliers = [
        Supplier(id=key, name=key.upper(), document_id=f"offer-{key}") for key in ("a", "b")
    ]
    results = [
        Result(
            requirement_id="req",
            supplier_id=s.id,
            status="fulfilled",
            rationale="The offer explicitly includes handling in cycle time.",
            evidence=[
                Evidence(document_id=s.document_id, section_id="s1", quote=texts[s.document_id])
            ],
            mode="copilot",
            model="test",
        )
        for s in suppliers
    ]
    project = Project(
        name="Test",
        is_demo=False,
        documents=documents,
        requirements=[requirement],
        suppliers=suppliers,
        results=results,
        matrix=matrix,
    )
    project.run.model = "test-model"
    for key, value in resolve_budgets(
        {"context_tokens": 100000, "max_output_tokens": 32768}, requested_input=60000
    ).items():
        setattr(project.run, key, value)
    return project


def test_missing_rubric_is_filled_during_scoring_without_skipping_the_criterion():
    from app.scoring_defaults import DEFAULT_RUBRIC_VERSION, DEFAULT_SCORING_RUBRIC

    project, client = project_fixture(), Client()
    project.matrix.criteria[0].rubric = ""
    matrix_revision = project.matrix.revision
    project_revision = project.revision
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    assert [s.points for s in project.matrix.scores] == [10, 7]
    assert project.matrix.criteria[0].rubric == DEFAULT_SCORING_RUBRIC
    assert project.matrix.criteria[0].rubric_default_version == DEFAULT_RUBRIC_VERSION
    assert project.matrix.revision == matrix_revision + 1
    assert project.revision == project_revision + 1
    assert project.matrix.history and project.history


def test_rubric_proposals_are_unconfirmed_and_include_every_supplier_original_evidence():
    project, client = project_fixture(), Client()
    assert asyncio.run(propose_scores(project, client, Store()))
    assert [s.points for s in project.matrix.scores] == [10, 7]
    assert not any(s.confirmed for s in project.matrix.scores)
    payload = client.calls[0][1]
    assert [s["supplier_id"] for s in payload["suppliers"]] == ["a", "b"]
    assert len(payload["source_fragments"]) == 3
    assert "including loading and unloading" in payload["source_fragments"][0]["text"]
    assert set(payload) == {
        "offer_scope",
        "criterion",
        "requirements",
        "suppliers",
        "source_fragments",
        "processing_notices",
    }
    assert payload["processing_notices"] == []
    assert "weights" not in str(payload) and "main" not in payload


@pytest.mark.parametrize(
    "kind", ["unknown", "duplicate", "missing", "out_of_bounds", "not_best_ten"]
)
def test_invalid_supplier_set_or_points_reject_whole_proposal(kind):
    project, client = project_fixture(), Client()
    if kind == "unknown":
        client.response["scores"][0]["supplier_id"] = "invented"
    elif kind == "duplicate":
        client.response["scores"][1]["supplier_id"] = "a"
    elif kind == "missing":
        client.response["scores"].pop()
    elif kind == "out_of_bounds":
        client.response["scores"][0]["points"] = 85
    else:
        client.response["scores"][0]["points"] = 9
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 2
    assert all(s.points is None for s in project.matrix.scores)
    assert project.analysis.stages["scoring"].status == "partial"
    assert any(
        i.criterion_id == "cycle" and i.status == "failed"
        for i in project.analysis.processing_issues.values()
    )


def test_confirmed_manual_review_is_never_replaced_by_model_proposal():
    project, client = project_fixture(), Client()
    project.matrix.scores = [
        ScoreReview(
            supplier_id="a",
            criterion_id="cycle",
            points=8,
            rationale="Manually reviewed comparative judgment.",
            confirmed=True,
        )
    ]
    asyncio.run(propose_scores(project, client, Store()))
    assert project.matrix.scores[0].points == 8 and project.matrix.scores[0].confirmed
    assert project.matrix.scores[1].points == 7 and not project.matrix.scores[1].confirmed
    assert len(client.calls[0][1]["suppliers"]) == 2
    assert all(
        any("manuell bestätigte Punkte" in warning for warning in score.warnings)
        for score in project.matrix.scores
    )


def test_oversized_source_requires_human_review_and_is_never_truncated():
    project, client = project_fixture(), Client()
    original = project.documents[1].sections[0].text
    project.documents[1].sections[0].text += " Additional context." * 20_000
    asyncio.run(propose_scores(project, client, Store()))
    assert client.calls == []
    assert all(s.points is None and not s.confirmed for s in project.matrix.scores)
    assert any("Eingabebudget" in i.reason for i in project.analysis.processing_issues.values())
    assert project.documents[1].sections[0].text.startswith(original)
    assert len(project.documents[1].sections[0].text) > 100_000


def test_output_overflow_is_human_review_not_partial_success():
    project, client = project_fixture(), Client()
    project.run.output_tokens = 4096
    client.response["scores"][0]["rationale"] = "Lengthy rationale " * 1000
    asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    assert all(s.points is None for s in project.matrix.scores)
    assert any("Ausgabegrenze" in i.reason for i in project.analysis.processing_issues.values())


def test_weight_only_change_reuses_durable_cached_scoring_job():
    project, client, store = project_fixture(), Client(), Store()
    asyncio.run(propose_scores(project, client, store))
    project.matrix.scenarios[0].main["performance"] = 0.75
    project.matrix.revision += 1
    project.matrix.scores = []
    asyncio.run(propose_scores(project, client, store))
    assert len(client.calls) == 1
    assert len(project.matrix.scores) == 2
    project.matrix.criteria[0].rubric += " New explicitly reviewed scoring anchor."
    asyncio.run(propose_scores(project, client, store))
    assert len(client.calls) == 2


def test_prior_not_evidenced_finding_does_not_hide_available_original_offer():
    project, client = project_fixture(), Client()
    project.results[1].status = "not_evidenced"
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    score = next(s for s in project.matrix.scores if s.supplier_id == "b")
    assert score.points == 7 and not score.confirmed
    assert any("bisheriger Befund nicht belegt" in warning for warning in score.warnings)
    supplier = next(s for s in client.calls[0][1]["suppliers"] if s["supplier_id"] == "b")
    assert supplier["evidence_available"]
    assert "10 seconds" in supplier["documents"][0]["sections"][0]["text"]


def test_pause_stops_before_a_new_job_and_preserves_state():
    project, client = project_fixture(), Client()
    project.run.pause_requested = True
    assert not asyncio.run(propose_scores(project, client, Store()))
    assert not client.calls and project.run.status == "paused"


def test_changed_source_rejects_stale_citation_without_stopping_another_criterion():
    from app.scoring import _payload

    project, client = project_fixture(), Client()
    project.documents[1].sections[0].text = "The document no longer contains the quoted statement."
    with pytest.raises(ValueError, match="Originalbeleg"):
        _payload(project, project.matrix.criteria[0])
    warranty = project.matrix.criteria[0].model_copy(deep=True)
    warranty.id = "warranty"
    warranty.title = "Warranty coverage"
    warranty.rubric = "Compare documented warranty coverage; best comparable supplier receives 10."
    warranty.requirement_ids = []
    project.matrix.criteria.append(warranty)
    for document, months in zip(project.documents[1:], [24, 12], strict=True):
        document.sections.append(
            Section(id="warranty", label="Warranty", text=f"Warranty coverage is {months} months.")
        )

    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1 and client.calls[0][1]["criterion"]["id"] == "warranty"
    assert all(s.points is None for s in project.matrix.scores if s.criterion_id == "cycle")
    assert [s.points for s in project.matrix.scores if s.criterion_id == "warranty"] == [10, 7]
    assert any(
        i.criterion_id == "cycle" and i.status == "failed"
        for i in project.analysis.processing_issues.values()
    )


def test_batched_scoring_receives_original_offer_order_tables_and_annexes_without_reference_blocks():
    from app.scoring import _payload

    project = project_fixture()
    project.run.analysis_mode = "catalogue_batched"
    offer = project.documents[1]
    offer.sections.append(
        Section(
            id="timing-table",
            label="Cycle assumptions",
            text="Operation | Duration\nLoading | 2 s",
            kind="table",
            source_part="word/document.xml",
            source_path="/body/tbl[1]",
            blocks=[{"row": 0, "column": 0, "text": "Operation"}],
        )
    )
    annex = Document(
        id="annex-a",
        name="Operating exceptions",
        kind="offer",
        sha256="annex-sha",
        size=42,
        sections=[
            Section(id="exception", label="Exceptions", text="Timing applies only after warm-up.")
        ],
    )
    project.documents.append(annex)
    project.suppliers[0].document_ids = [offer.id, annex.id]
    payload = _payload(project, project.matrix.criteria[0])

    suppliers = {s["supplier_id"]: s for s in payload["suppliers"]}
    # The cited section and its neighbour reach the model in original order; the annex
    # without citations for this criterion is left to the completed comparison.
    assert [d["document_id"] for d in suppliers["a"]["documents"]] == [offer.id]
    assert suppliers["a"]["documents"][0]["excerpt"] is True
    assert [s["id"] for s in suppliers["a"]["documents"][0]["sections"]] == ["e1", "e2"]
    # Original text reaches the model with short aliases; labels and raw formatting stay stored.
    assert suppliers["a"]["documents"][0]["sections"][1] == {
        "id": "e2",
        "kind": "table",
        "text": "Operation | Duration\nLoading | 2 s",
    }
    assert "complete offer" in payload["offer_scope"]
    assert [d["document_id"] for d in suppliers["b"]["documents"]] == ["offer-b"]
    assert "evidence" not in payload["requirements"][0]
    assert all(source["kind"] == "offer" for source in payload["source_fragments"])


def test_missing_annex_remains_visible_while_the_available_offer_is_scored():
    project, client = project_fixture(), Client()
    project.suppliers[0].document_ids = ["offer-a", "missing-annex"]
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    supplier = next(s for s in client.calls[0][1]["suppliers"] if s["supplier_id"] == "a")
    assert supplier["unavailable_document_ids"] == ["missing-annex"]
    score = next(s for s in project.matrix.scores if s.supplier_id == "a")
    assert score.points == 10
    assert any("missing-annex" in warning for warning in score.warnings)


def test_no_assigned_requirements_still_compares_criterion_against_original_offers():
    project, client = project_fixture(), Client()
    project.matrix.criteria[0].requirement_ids = []
    project.requirements[0].criterion_ids = []
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    payload = client.calls[0][1]
    assert payload["requirements"] == []
    assert all(s["documents"] and s["evidence_available"] for s in payload["suppliers"])
    assert [s.points for s in project.matrix.scores] == [10, 7]
    assert all(
        any("Keine Anforderungen zugeordnet" in w for w in s.warnings)
        for s in project.matrix.scores
    )


def test_upstream_gaps_reach_model_and_persist_as_supplier_scoped_warnings():
    from app.processing_issues import issue_key, note_issue

    project, client = project_fixture(), Client()
    note_issue(project, "reference", "ref", reason="Referenz enthält Leselücken.", warning=True)
    note_issue(
        project,
        "comparison",
        "req:a",
        reason="Einzelvergleich A noch offen.",
        warning=True,
        requirement_id="req",
        supplier_id="a",
    )
    note_issue(
        project,
        "comparison",
        "else:b",
        reason="Anderes Kriterium noch offen.",
        warning=True,
        requirement_id="not-assigned",
        supplier_id="b",
    )
    note_issue(
        project,
        "comparison",
        "supplier-b",
        reason="Angebotsanhang B ist unvollständig.",
        warning=True,
        supplier_id="b",
    )
    note_issue(project, "scoring", "dependency:cycle", reason="Alte Sperre", blocked=True)
    project.requirements[0].comparison_uncertainty = "Entladebedingung ist unklar."
    project.results = []
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    assert [s.points for s in project.matrix.scores] == [10, 7]
    notices = client.calls[0][1]["processing_notices"]
    assert {notice["reason"] for notice in notices} == {
        "Referenz enthält Leselücken.",
        "Einzelvergleich A noch offen.",
        "Angebotsanhang B ist unvollständig.",
    }
    for score in project.matrix.scores:
        assert "Referenz enthält Leselücken." in score.warnings
        assert any("Entladebedingung ist unklar" in warning for warning in score.warnings)
        assert any(
            "Angebotsvergleich noch nicht vorhanden" in warning for warning in score.warnings
        )
        assert ("Einzelvergleich A noch offen." in score.warnings) == (score.supplier_id == "a")
        assert ("Angebotsanhang B ist unvollständig." in score.warnings) == (
            score.supplier_id == "b"
        )
    assert (
        project.analysis.processing_issues[issue_key("scoring", "dependency:cycle")].status
        == "resolved"
    )
    assert project.analysis.processing_issues[issue_key("reference", "ref")].status == "warning"


def test_absent_original_offer_rejects_numeric_points_but_accepts_other_supplier_score():
    from app.scoring import PointResponse, _payload, _validate_proposals

    project, client = project_fixture(), Client()
    project.documents = [d for d in project.documents if d.id != "offer-b"]
    project.results = [r for r in project.results if r.supplier_id != "b"]
    payload = _payload(project, project.matrix.criteria[0])
    supplier = next(s for s in payload["suppliers"] if s["supplier_id"] == "b")
    assert not supplier["evidence_available"] and supplier["documents"] == []
    with pytest.raises(ValueError, match="Ohne Originalangebot"):
        _validate_proposals(PointResponse.model_validate(client.response), payload)

    client.response["scores"][1]["points"] = None
    client.response["scores"][1]["rationale"] = "Originalangebot fehlt; kein belegbarer Punktwert."
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    assert [s.points for s in project.matrix.scores] == [10, None]
    assert any("Keine aktiven Angebotsdokumente" in w for w in project.matrix.scores[1].warnings)


def test_model_may_leave_one_supplier_open_without_discarding_other_numeric_scores():
    project, client = project_fixture(), Client()
    client.response["scores"][1]["points"] = None
    client.response["scores"][1]["rationale"] = (
        "Die angegebenen Betriebsbedingungen sind nicht vergleichbar."
    )
    assert asyncio.run(propose_scores(project, client, Store()))
    assert len(client.calls) == 1
    assert [s.points for s in project.matrix.scores] == [10, None]
    assert not any(s.confirmed for s in project.matrix.scores)


def test_scoring_archives_and_migrates_only_known_historical_factual_gates():
    from app.processing_issues import note_issue

    class ArchivingStore(Store):
        def __init__(self):
            super().__init__()
            self.archives = []

        def archive(self, project, reason):
            self.archives.append((project.model_copy(deep=True), reason))

    project, client, store = project_fixture(), Client(), ArchivingStore()
    reasons = [
        "Die Anforderung enthält ungeklärten Referenzkontext.",
        "Es liegt kein vergleichbarer Anforderungskatalog vor.",
        "Dieses eingebettete Objekt kann nicht erfasst werden.",
        "Nicht erfasste Word-Objekte sind in der Quellenansicht aufgeführt.",
    ]
    migrated = [
        note_issue(project, "reference", f"old-{index}", blocked=True, reason=reason)
        for index, reason in enumerate(reasons)
    ]
    untouched = [
        note_issue(project, "reference", "failed", reason=reasons[0]),
        note_issue(
            project, "reference", "technical", blocked=True, reason="Kontextbudget überschritten."
        ),
        note_issue(project, "reference", "unknown", blocked=True, reason=reasons[0] + " Zusatz"),
    ]
    prior_issues = {
        i: issue.model_dump() for i, issue in project.analysis.processing_issues.items()
    }
    old_revision = project.matrix.revision
    assert asyncio.run(propose_scores(project, client, store))

    assert len(client.calls) == 1 and len(store.archives) == 1
    assert project.matrix.revision == old_revision + 1
    assert all(
        store.archives[0][0].analysis.processing_issues[i].status == "blocked" for i in migrated
    )
    for identifier in migrated:
        assert project.analysis.processing_issues[identifier].model_dump() == {
            **prior_issues[identifier],
            "status": "warning",
        }
    for identifier in untouched:
        assert (
            project.analysis.processing_issues[identifier].model_dump() == prior_issues[identifier]
        )
    assert [s.points for s in project.matrix.scores] == [10, 7]


def test_scoring_excerpts_cited_sections_with_neighbours_and_preceding_heading():
    from app.scoring import _payload

    project = project_fixture()
    offer = project.documents[1]
    heading = Section(
        id="h",
        label="Heading",
        text="Leistungsdaten",
        kind="paragraph",
        blocks=[
            {
                "type": "paragraph",
                "formatting": [
                    {
                        "tag": "pPr",
                        "attributes": {},
                        "children": [
                            {"tag": "outlineLvl", "attributes": {"val": "0"}, "children": []}
                        ],
                    }
                ],
            }
        ],
    )
    filler = [Section(id=f"f{i}", label=f"F{i}", text=f"Unrelated clause {i}.") for i in range(6)]
    cited = offer.sections[0]
    offer.sections = [
        heading,
        *filler,
        cited,
        *[s.model_copy(update={"id": "after-" + s.id}) for s in filler],
    ]
    payload = _payload(project, project.matrix.criteria[0])
    documents = next(s for s in payload["suppliers"] if s["supplier_id"] == "a")["documents"]
    # Aliases follow the original order: h=e1, f0..f5=e2..e7, s1=e8, after-f0..=e9..
    assert [s["id"] for s in documents[0]["sections"]] == ["e1", "e6", "e7", "e8", "e9", "e10"]
    assert [s["text"] for s in documents[0]["sections"]][:3] == [
        "Leistungsdaten",
        "Unrelated clause 4.",
        "Unrelated clause 5.",
    ]
    assert documents[0]["omitted_sections"] == len(offer.sections) - 6


def test_criterion_without_requirements_is_scored_against_complete_offers():
    from app.scoring import _payload

    project = project_fixture()
    project.matrix.criteria[0].requirement_ids = []
    project.requirements[0].criterion_ids = []
    project.documents[1].sections.append(Section(id="s2", label="Page 2", text="More details."))
    payload = _payload(project, project.matrix.criteria[0])
    documents = next(s for s in payload["suppliers"] if s["supplier_id"] == "a")["documents"]
    assert "offer_scope" not in payload
    assert "excerpt" not in documents[0]
    assert [s["id"] for s in documents[0]["sections"]] == ["e1", "e2"]
