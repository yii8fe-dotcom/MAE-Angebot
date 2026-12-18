"""Supplier session, validation, durable reuse and scoring integration without a provider."""

import asyncio
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.evaluation.scoring import _payload, propose_scores
from app.domain.processing_issues import note_issue, open_issues
from app.infrastructure.work_pool import PauseRequested
from tests.application.analysis.pipeline.test_catalogue_comparison import (
    FakeClient,
    execute,
    project_fixture,
)
from tests.application.evaluation.test_scoring import project_fixture as scoring_project


def project_with_criteria(suppliers=1):
    project = project_fixture(count=1, suppliers=suppliers)
    project.matrix = scoring_project().matrix
    base = project.matrix.criteria[0]
    project.matrix.criteria = [
        base.model_copy(update={"id": "c1", "requirement_ids": []}),
        base.model_copy(update={"id": "direct", "requirement_ids": ["r000"]}),
        base.model_copy(update={"id": "service", "title": "Montage", "requirement_ids": []}),
        base.model_copy(update={"id": "experience", "title": "Erfahrung", "requirement_ids": []}),
        base.model_copy(update={"id": "inactive", "active": False, "requirement_ids": []}),
    ]
    return project


async def cited_fact(session, request, response):
    if request["task"] == "criterion_evidence":
        doc = session.documents[0]
        quote = {
            "document_id": doc["document_id"],
            "section_id": "s1",
            "quote": "Installation included.",
        }
        response["entries"][0].update(fact="Montage enthalten.", evidence=[quote])
    return response


@pytest.fixture
def sheet_client():
    client = FakeClient(cited_fact)
    client.score_inputs = []

    async def score(kind, payload, schema, model):
        client.score_inputs.append(payload)
        return {
            "complete": True,
            "scores": [{"supplier_id": "supplier-0", "points": 10, "rationale": "Gleichwertig."}],
        }

    client.run_structured_task = score
    return client


def test_one_sheet_per_open_supplier_session_is_stored_reused_and_scoped(tmp_path, sheet_client):
    project, store = project_with_criteria(suppliers=2), ProjectStore(tmp_path)
    assert execute(project, sheet_client, store)
    assert len(sheet_client.sessions) == 2
    for session in sheet_client.sessions:
        comparison, sheet = session.requests
        assert sheet["task"] == "criterion_evidence" and session.disconnected
        assert "offer_documents" in comparison["source_data"]
        assert sheet["source_data"] == {
            "criteria": [
                c.model_dump(include={"id", "title", "explanation"})
                for c in project.matrix.criteria[2:4]
            ]
        }
    store = ProjectStore(tmp_path)
    current = store.get(project.id)
    current.run.id = "new-run"
    current.suppliers[0].internal_notes = "Lieferbewertung 92 %."
    # Changing internal information affects scoring, not facts extracted from the offer.
    fresh_client = FakeClient()
    assert execute(current, fresh_client, store)
    assert not any(req["task"] == "criterion_evidence" for _, req in fresh_client.calls)
    fresh_client.calls.clear()
    assert execute(current, fresh_client, store) and not fresh_client.calls
    for index, criterion in enumerate(current.matrix.criteria[2:4]):
        payload = _payload(current, criterion)
        assert (
            payload["supplier_information"]["supplier-0"]["internal_information"]
            == "Lieferbewertung 92 %."
        )
        for supplier, row in zip(current.suppliers, payload["suppliers"], strict=True):
            (fact,) = row["criterion_evidence"]
            if index == 0:
                assert fact["fact"] == "Montage enthalten."
                assert fact["evidence"][0]["document_id"] == supplier.document_id
            else:
                assert fact == {"fact": "Keine Aussage im Angebot", "evidence": []}
        assert len(payload["source_fragments"]) == (2 if index == 0 else 0)
    assert not open_issues(current)


def test_no_sheet_call_when_all_active_criteria_are_assigned(tmp_path, sheet_client):
    project = project_with_criteria()
    project.matrix.criteria = [*project.matrix.criteria[:2], project.matrix.criteria[-1]]
    assert execute(project, sheet_client, ProjectStore(tmp_path))
    assert [req["task"] for _, req in sheet_client.calls] == ["comparison_batch"]
    assert not project.analysis.criterion_evidence


def test_valid_entry_for_every_requested_criterion_needs_no_warning(tmp_path):
    project = project_with_criteria()

    async def extra_rows(session, request, response):
        if request["task"] == "criterion_evidence":
            response["entries"].extend([{}, {"criterion_id": "extra", "fact": "Unbelegt"}])
        return response

    store = ProjectStore(tmp_path)
    assert execute(project, FakeClient(extra_rows), store)
    assert len(project.analysis.criterion_evidence["supplier-0"].entries) == 2
    assert not open_issues(project, include_warnings=True)
    note_issue(project, "criterion_evidence", "supplier-0", warning=True, reason="Alter Hinweis.")
    resumed = FakeClient()
    assert execute(project, resumed, store)
    assert resumed.calls == [] and not open_issues(project, include_warnings=True)


def test_truncated_response_keeps_verifiable_facts_but_cannot_establish_silence(tmp_path):
    project = project_with_criteria()

    async def truncated(session, request, response):
        if request["task"] == "criterion_evidence":
            session.options["on_event"](
                SimpleNamespace(
                    type="assistant.usage", data=SimpleNamespace(finish_reason="length")
                )
            )
        return await cited_fact(session, request, response)

    assert execute(project, FakeClient(truncated), ProjectStore(tmp_path))
    (entry,) = project.analysis.criterion_evidence["supplier-0"].entries
    assert entry.fact == "Montage enthalten."
    (issue,) = open_issues(project, include_warnings=True)
    assert issue.status == "warning" and issue.job_id


def test_pause_before_sheet_resumes_with_full_offer_and_refreshes_changed_inputs(
    tmp_path, sheet_client
):
    project, store = project_with_criteria(), ProjectStore(tmp_path)

    async def pause(session, request, response):
        project.run.pause_requested = True
        return response

    sheet_client.behavior = pause
    with pytest.raises(PauseRequested):
        execute(project, sheet_client, store)
    assert len(project.results) == 1 and not project.analysis.criterion_evidence
    store = ProjectStore(tmp_path)
    current = store.get(project.id)
    current.run.pause_requested = False
    for change in ("resume", "criterion", "offer"):
        if change == "criterion":
            current.matrix.criteria[2].explanation += " Vergleich der Montagekosten."
        if change == "offer":
            current.documents[-1].revision += 1
        client = FakeClient()
        assert execute(current, client, store)
        (session,) = client.sessions
        assert session.requests[-1]["task"] == "criterion_evidence"
        assert "offer_documents" in session.requests[0]["source_data"]
        if change != "offer":
            assert len(session.requests) == 1


def test_invalid_facts_are_discarded_individually_without_turning_missing_into_silence(
    tmp_path, sheet_client
):
    project = project_with_criteria()

    async def invalid(session, request, response):
        if request["task"] == "criterion_evidence":
            await cited_fact(session, request, response)
            valid = response["entries"][0]
            citation = valid["evidence"][0]
            response["entries"] = [
                valid,
                {**valid, "fact": "Missing citation", "evidence": []},
                {**valid, "fact": "Wrong quote", "evidence": [{**citation, "quote": "Invented"}]},
                {**valid, "fact": "Wrong source", "evidence": [{**citation, "document_id": "ref"}]},
                {**valid, "criterion_id": "other"},
                {"fact": []},
            ]
        return response

    sheet_client.behavior = invalid
    store = ProjectStore(tmp_path)
    assert execute(project, sheet_client, store)
    saved = ProjectStore(tmp_path).get(project.id)
    (entry,) = saved.analysis.criterion_evidence["supplier-0"].entries
    assert entry.fact == "Montage enthalten."
    (issue,) = open_issues(saved, include_warnings=True)
    assert issue.status == "warning" and issue.supplier_id == "supplier-0"
    missing = _payload(saved, saved.matrix.criteria[3])["suppliers"][0]
    assert missing["criterion_evidence"] == [] and missing["data_gaps"]
    assert execute(project, sheet_client, store) and len(sheet_client.calls) == 2


@pytest.mark.parametrize("failure", ["budget", "transport", "malformed"])
def test_sheet_failure_warns_and_scoring_continues(tmp_path, sheet_client, failure):
    project, store = project_with_criteria(), ProjectStore(tmp_path)
    if failure == "budget":
        project.matrix.criteria[2].explanation = "Ein ausführliches Kriterium. " * 3000
        project.run.job_input_tokens = 16000

    async def fail(session, request, response):
        if request["task"] == "criterion_evidence":
            if failure == "transport":
                raise RuntimeError("refused")
            return "{"
        return response

    sheet_client.behavior = fail
    assert execute(project, sheet_client, store)
    assert len(project.results) == 1
    (issue,) = open_issues(project, include_warnings=True)
    assert issue.status == "warning" and "Belegblatt" in issue.reason
    assert len(sheet_client.calls) == (1 if failure == "budget" else 2)
    before = len(sheet_client.calls)
    assert asyncio.run(propose_scores(project, sheet_client, store))
    assert len(sheet_client.calls) == before
    assert any(p["criterion"]["id"] == "experience" for p in sheet_client.score_inputs)
    assert next(s.points for s in project.matrix.scores if s.criterion_id == "experience") == 10


def test_scoring_backfills_an_older_checkpoint_with_no_requirement_packets(tmp_path, sheet_client):
    project, store = project_with_criteria(), ProjectStore(tmp_path)
    project.requirements = []
    project.matrix.criteria = project.matrix.criteria[2:4]
    project.analysis.comparison_plan = None
    # An own model for the points never reads the offers.
    project.run.scoring_model = "points-model"
    project.run.scoring_context_tokens = project.run.context_tokens
    project.run.scoring_input_tokens = project.run.job_input_tokens
    project.run.scoring_output_tokens = project.run.output_tokens
    store.save(project)
    assert asyncio.run(propose_scores(project, sheet_client, store))
    assert {s.options["model"] for s in sheet_client.sessions} == {project.run.model}
    (request,) = sheet_client.sessions[0].requests
    assert request["source_data"]["offer_documents"]
    assert {
        p["suppliers"][0]["criterion_evidence"][0]["fact"] for p in sheet_client.score_inputs
    } == {
        "Montage enthalten.",
        "Keine Aussage im Angebot",
    }
    assert asyncio.run(propose_scores(project, sheet_client, store))
    assert len(sheet_client.calls) == 1 and len(sheet_client.score_inputs) == 2
