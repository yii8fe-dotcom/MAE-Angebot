"""Offline completion passes through the normal engine entry point."""

import asyncio
from collections import Counter
from unittest.mock import AsyncMock

import pytest

from app.adapters.outbound.documents.pdf_assets import PageRenderError
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import TaskValidationError
from app.application.ingestion.preprocessing import prepare_documents
from app.application.ports import model_provider
from app.application.workflow.engine import Engine
from app.domain.models import Section, StartRequest
from app.domain.processing_issues import note_issue, open_issues
from app.domain.word_blocks import WORD_IMPORT_VERSION
from tests.application.analysis.pipeline.test_catalogue_comparison import (
    FakeClient as CatalogueClient,
)
from tests.application.analysis.pipeline.test_catalogue_comparison import project_fixture
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel
from tests.application.analysis.tasks.test_provider_failure_scope import SDK_EXHAUSTED
from tests.application.evaluation.test_scoring import project_fixture as scoring_project
from tests.application.ingestion.test_vision import FakeClient as VisionClient


class Client(CatalogueClient, VisionClient):
    def __init__(self, behavior):
        VisionClient.__init__(self)
        CatalogueClient.__init__(self, behavior, telemetry=False)
        self.extraction = FakeModel()

    async def models(self, request):
        response = await super().models(request)
        response.models[0].id = "offline-model"
        return response

    async def run_structured_task(self, kind, payload, schema, model):
        response = await self.extraction.run_structured_task(kind, payload, schema, model)
        if kind == "reference":
            row = response["requirements"][0]
            row["comparison_uncertainty"] = "Die Variante ist in der Quelle offen."
            response["requirements"].append({**row, "text": "Separate Montagezusage."})
            response["uncertainty"] = "Lokale Lesart."
        if kind == "document_structuring":
            response["uncertainty"] = "Unklare Blockgrenze."
        return response


async def run_project(project, store, **options):
    engine = Engine(store)
    engine.start(
        project, StartRequest(mode="copilot", model="offline-model", consent=True, **options)
    )
    await engine.tasks[project.id]


@pytest.mark.parametrize("over_budget", [False, True])
def test_rejected_page_recovers_once_and_other_supplier_results_are_reused(
    tmp_path, monkeypatch, over_budget
):
    project = project_fixture(count=1, suppliers=2)
    for doc in project.documents:
        doc.name = doc.id + ".txt"
    first, second = project.documents[1:]
    for doc in (first, second):
        doc.reader, doc.read_complete, doc.sections = "copilot_vision", False, []
        doc.page_count = 1
    if over_budget:
        first.page_count = 2
    pages = Counter()

    async def read_page(client, document, page, *_args, **_options):
        key = document.id, page
        pages[key] += 1
        if document is first and page == 1 and pages[key] == 1:
            rejection = TaskValidationError("Ungültige Bildantwort.")
            rejection.recoverable_for_item = True
            rejection.response_failure_reason = "schema_invalid"
            raise rejection
        if page == 2:
            raise PageRenderError("Seitenbild überschreitet das Bildlimit.")
        return Section(id="p1", label="Seite 1", text="Yes.", page_number=page), []

    client = Client(None)
    monkeypatch.setattr(model_provider(), "new_client", lambda: client)
    monkeypatch.setattr("app.application.ingestion.preprocessing.read_page", read_page)
    asyncio.run(run_project(project, ProjectStore(tmp_path)))
    expected = {(first.id, 1): 2, (second.id, 1): 1}
    if over_budget:
        expected[first.id, 2] = 1
    assert pages == expected
    assert [s.documents[0]["document_id"] for s in client.sessions] == [second.id, first.id]
    assert len(project.results) == 4
    assert len(open_issues(project)) == int(over_budget)
    assert project.run.status == ("completed_with_warnings" if over_budget else "completed")


@pytest.mark.parametrize(
    "case", ["normal", "recovers", "persistent", "provider", "unreadable", "warning"]
)
def test_completion_retries_only_unanswered_pairs_once(case, tmp_path, monkeypatch):
    project = project_fixture(count=1, suppliers=3)
    for document in project.documents:
        document.name = document.id + ".txt"
    if case == "unreadable":
        project.documents[1].sections[0].text = ""
    if case == "warning":
        doc = project.documents[1]
        doc.name = "Teilangebot.docx"
        doc.importer_version = WORD_IMPORT_VERSION
        doc.unprocessed_objects = [{"reason": "Objekt ohne Text."}]
    calls = Counter()

    async def compare(session, request, response):
        supplier = session.documents[0]["document_id"]
        for row in response["results"]:
            key = supplier, row["requirement_id"]
            calls[key] += 1
            if key == ("offer-0", project.requirements[0].id) and (
                case == "persistent" or (case == "recovers" and calls[key] <= 2)
            ):
                row["evidence"][0]["quote"] = "Erfundener Wortlaut."
        if (
            case == "provider"
            and supplier == "offer-0"
            and calls[supplier, project.requirements[0].id] == 1
        ):
            raise RuntimeError(SDK_EXHAUSTED + "HTTP 503 temporarily unavailable")
        return response

    client, store = Client(compare), ProjectStore(tmp_path)
    monkeypatch.setattr(model_provider(), "new_client", lambda: client)
    preparation = AsyncMock(wraps=prepare_documents)
    monkeypatch.setattr("app.application.workflow.engine.prepare_documents", preparation)

    asyncio.run(run_project(project, store, job_input_tokens=16000))
    saved = ProjectStore(tmp_path).get(project.id)
    assert preparation.await_count == (2 if case in {"recovers", "persistent", "provider"} else 1)
    expected = Counter(
        {(s.document_id, r.id): 1 for s in saved.suppliers for r in saved.requirements}
    )
    first = ("offer-0", saved.requirements[0].id)
    if case == "unreadable":
        expected = Counter({key: n for key, n in expected.items() if key[0] != "offer-0"})
    if case in {"recovers", "persistent"}:
        expected[first] = 3 if case == "recovers" else 4
    if case == "provider":
        expected.update({key: 1 for key in expected if key[0] == "offer-0"})
    assert calls == expected
    assert Counter(k for k, _, _ in client.extraction.calls) == {
        "document_structuring": 1,
        "reference": 1,
        "requirement_deduplication": 1,
        "mapping": 1,
    }
    assert saved.run.status == (
        "completed_with_warnings" if case in {"unreadable", "persistent"} else "completed"
    )
    # One open point per cause: the unreadable offer, not each of its requirements.
    assert len(open_issues(saved)) == {"unreadable": 1, "persistent": 1}.get(case, 0)
    assert len(saved.results) == {"unreadable": 4, "persistent": 5}.get(case, 6)
    assert all(r.comparison_uncertainty for r in saved.requirements)
    assert all(not r.clarification for r in saved.results)
    assert saved.analysis.warnings == [] and saved.analysis.review_required == []
    assert bool(
        [i for i in saved.analysis.processing_issues.values() if i.status == "warning"]
    ) == (case == "warning")


def test_scoring_completion_reuses_accepted_scores_and_defers_actual_output_overflow(
    tmp_path, monkeypatch
):
    project = scoring_project()
    base = project.matrix.criteria[0]
    project.matrix.criteria = [
        base.model_copy(update={"id": key, "title": key}) for key in ("valid", "repair", "overflow")
    ]
    counts = Counter()
    client = Client(None)
    extract = client.run_structured_task

    async def answer(kind, payload, schema, model):
        if kind != "criterion_scoring":
            return await extract(kind, payload, schema, model)
        key = payload["criterion"]["id"]
        counts[key] += 1
        rows = [
            {"supplier_id": s.id, "points": 10, "rationale": "Gleichwertig."}
            for s in project.suppliers
        ]
        if key == "repair" and counts[key] <= 2:
            rows[0]["points"] = 15
        if key == "overflow":
            rows[0]["rationale"] *= 1000
        return {"complete": True, "scores": rows}

    client.run_structured_task = answer
    monkeypatch.setattr(model_provider(), "new_client", lambda: client)
    asyncio.run(
        run_project(
            project, ProjectStore(tmp_path), output_tokens=4096, budget_strategy="utf8-bound"
        )
    )
    saved = ProjectStore(tmp_path).get(project.id)
    assert counts == {"valid": 1, "repair": 3, "overflow": 1}
    [issue] = open_issues(saved)
    assert issue.criterion_id == "overflow" and not issue.retryable
    assert saved.run.status == "completed_with_warnings"
    [review] = saved.analysis.review_required
    assert "overflow" in review


@pytest.mark.parametrize("stop", ["pause", "cancel", "outage", "quota", "auth"])
def test_interrupted_run_leaves_recovery_to_resume(tmp_path, monkeypatch, stop):
    project = project_fixture(count=1, suppliers=4)
    for doc in project.documents:
        doc.name = doc.id + ".txt"
    active_call = asyncio.Event()

    async def interrupt(session, request, response):
        if stop == "outage":
            raise RuntimeError(SDK_EXHAUSTED + "HTTP 503 temporarily unavailable")
        if session.documents[0]["document_id"] == "offer-0":
            return "{"
        if stop == "pause":
            project.run.pause_requested = True
        elif stop == "cancel":
            active_call.set()
            await asyncio.Future()
        else:
            raise RuntimeError("HTTP 403 forbidden" if stop == "auth" else "monthly quota exceeded")
        return response

    client = Client(interrupt)
    monkeypatch.setattr(model_provider(), "new_client", lambda: client)
    prepare = AsyncMock(wraps=prepare_documents)
    monkeypatch.setattr("app.application.workflow.engine.prepare_documents", prepare)

    async def run():
        engine = Engine(ProjectStore(tmp_path))
        engine.start(project, StartRequest(mode="copilot", model="offline-model", consent=True))
        if stop == "cancel":
            await asyncio.wait_for(active_call.wait(), 5)
            await engine.control(project, "cancel")
        await engine.tasks[project.id]

    asyncio.run(run())
    assert prepare.await_count == 1
    assert project.run.status == {"pause": "paused", "cancel": "cancelled"}.get(stop, "failed")
    assert any(i.retryable for i in open_issues(project))


def test_resume_clears_retired_source_unit_and_settled_review_entries(tmp_path, monkeypatch):
    project = project_fixture(count=1)
    for doc in project.documents:
        doc.name = doc.id + ".txt"
    client, store = Client(None), ProjectStore(tmp_path)
    monkeypatch.setattr(model_provider(), "new_client", lambda: client)
    asyncio.run(run_project(project, store))
    assert project.run.status == "completed"
    old = note_issue(
        project, "reference_extraction", "previous-source-group", reason="Alter Block."
    )
    human = "Fachliche Prüfung einer früheren Anforderung wurde ersetzt."
    project.analysis.warnings = [human]
    project.analysis.review_required = ["alter-paarhinweis"]
    store.save(project)
    before = len(client.calls), len(client.extraction.calls)
    asyncio.run(run_project(project, store))
    assert (
        project.run.status == "completed"
        and project.analysis.processing_issues[old].status == "resolved"
    )
    assert project.analysis.review_required == [] and project.analysis.warnings == [human]
    assert (len(client.calls), len(client.extraction.calls)) == before
