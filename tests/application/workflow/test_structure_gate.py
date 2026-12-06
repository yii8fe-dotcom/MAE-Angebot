"""Offline engine regressions for the document plans required by each comparison mode."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.document_structure import (
    REJECTED_ELEMENT,
    structure_documents,
)
from app.application.analysis.pipeline.evidence_pipeline import MANUAL_SOURCE
from app.application.evaluation.scoring import propose_scores
from app.application.ingestion.preprocessing import prepare_documents
from app.application.ports import model_provider
from app.domain.processing_issues import open_issues
from tests.application.analysis.pipeline.test_catalogue_comparison import project_fixture
from tests.application.analysis.tasks.test_provider_failure_scope import SDK_EXHAUSTED
from tests.application.workflow.test_engine_completion import Client, run_project


class StructureClient(Client):
    def __init__(self):
        super().__init__(None)
        self.replies = {}
        self.tasks = []

    async def run_structured_task(self, kind, payload, schema, model):
        document_id = payload.get("document_id")
        self.tasks.append((kind, document_id))
        if kind == "document_structuring" and self.replies.get(document_id):
            reply = self.replies[document_id].pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return await super().run_structured_task(kind, payload, schema, model)


@pytest.fixture
def model(monkeypatch):
    client = StructureClient()
    monkeypatch.setattr(model_provider(), "new_client", lambda: client)
    return client


@pytest.fixture
def project():
    project = project_fixture(count=1)
    project.requirements[0].original_source = MANUAL_SOURCE
    project.run.reasoning_effort = None
    for document in project.documents:
        document.name = document.id + ".txt"
    return project


def disconnect():
    return RuntimeError(SDK_EXHAUSTED + "peer closed connection without sending TLS close_notify")


def test_failed_reference_stops_before_extraction_and_can_resume(
    tmp_path, project, model, monkeypatch
):
    reference, offer = project.documents
    model.replies[reference.id] = [disconnect(), disconnect()]
    prepare = AsyncMock(wraps=prepare_documents)
    monkeypatch.setattr("app.application.workflow.engine.prepare_documents", prepare)
    score = AsyncMock(wraps=propose_scores)
    monkeypatch.setattr("app.application.workflow.engine.propose_scores", score)
    store = ProjectStore(tmp_path)
    asyncio.run(run_project(project, store))

    store = ProjectStore(tmp_path)
    saved = store.get(project.id)
    assert saved.run.status == "failed" and saved.run.stage == "document_structuring"
    assert f"Lastenheft „{reference.name}“" in saved.run.error
    assert "Verbindung" in saved.run.error and "Fortsetzen" in saved.run.error
    assert prepare.await_count == 1
    score.assert_not_awaited()
    assert model.tasks == [("document_structuring", reference.id)] * 2
    assert not model.sessions and not saved.results
    assert set(saved.analysis.stages) == {"document_structuring"}
    [issue] = saved.analysis.processing_issues.values()
    assert issue.document_id == reference.id and issue.retryable and issue.attempts == 2
    assert saved.analysis.stages["document_structuring"].status == "partial"
    assert saved.analysis.stages["document_structuring"].issue_ids == [issue.id]

    asyncio.run(run_project(saved, store))
    assert saved.run.status == "completed" and saved.run.error is None
    assert saved.analysis.processing_issues[issue.id].status == "resolved"
    assert offer.id not in saved.analysis.document_plans and saved.results


def test_retries_only_missing_plan_before_first_extraction(tmp_path, project, model, monkeypatch):
    reference = project.documents[0]
    appendix = reference.model_copy(update={"id": "appendix", "name": "Anhang.txt"})
    project.documents.append(appendix)
    model.replies[reference.id] = [disconnect()]
    structure = AsyncMock(wraps=structure_documents)
    monkeypatch.setattr(
        "app.application.analysis.pipeline.evidence_pipeline.structure_documents", structure
    )
    asyncio.run(run_project(project, ProjectStore(tmp_path)))

    assert model.tasks[:3] == [
        ("document_structuring", reference.id),
        ("document_structuring", appendix.id),
        ("document_structuring", reference.id),
    ]
    assert [call.args[2] for call in structure.await_args_list] == [
        [reference, appendix],
        [reference],
    ]
    assert model.tasks[3][0] == "reference"
    assert project.run.status == "completed" and project.results
    [issue] = project.analysis.processing_issues.values()
    assert issue.document_id == reference.id and issue.status == "resolved"
    assert project.analysis.stages["document_structuring"].status == "completed"


def test_pause_during_retry_keeps_the_issue_open_until_resume(tmp_path, project, model):
    reference = project.documents[0]
    model.replies[reference.id] = [disconnect()]
    reply = model.run_structured_task
    observed = []

    async def pause_during_retry(kind, payload, schema, selected_model):
        if kind == "document_structuring" and model.tasks:
            observed.extend(i.status for i in project.analysis.processing_issues.values())
            project.run.pause_requested = True
        return await reply(kind, payload, schema, selected_model)

    model.run_structured_task = pause_during_retry
    asyncio.run(run_project(project, ProjectStore(tmp_path)))
    store = ProjectStore(tmp_path)
    saved = store.get(project.id)
    assert saved.run.status == "paused" and reference.id not in saved.analysis.document_plans
    assert observed == ["failed"]
    [issue] = open_issues(saved)
    assert issue.document_id == reference.id and not saved.results

    model.run_structured_task = reply
    asyncio.run(run_project(saved, store))
    assert saved.run.status == "completed" and saved.results
    assert saved.analysis.processing_issues[issue.id].status == "resolved"


@pytest.mark.parametrize("mode", ["targeted", "exhaustive"])
def test_missing_offer_plan_stops_modes_that_use_offer_blocks(tmp_path, project, model, mode):
    reference, offer = project.documents
    appendix = offer.model_copy(update={"id": "appendix", "name": "Preisblatt.txt"})
    project.documents.append(appendix)
    project.suppliers[0].document_ids.append(appendix.id)
    for document in (offer, appendix):
        model.replies[document.id] = [disconnect(), disconnect()]
    asyncio.run(run_project(project, ProjectStore(tmp_path), analysis_mode=mode))

    assert project.run.status == "failed" and project.run.error.count("Verbindung") == 1
    for document in (offer, appendix):
        assert f"Angebot „{document.name}“" in project.run.error
    assert sorted(i.document_id for i in open_issues(project)) == sorted([offer.id, appendix.id])
    assert model.tasks == [
        ("document_structuring", reference.id),
        ("document_structuring", offer.id),
        ("document_structuring", appendix.id),
        ("document_structuring", offer.id),
        ("document_structuring", appendix.id),
    ]
    assert not project.results and set(project.analysis.document_plans) == {reference.id}


def test_missing_plan_after_model_rejection_preserves_prior_results(tmp_path, project, model):
    store = ProjectStore(tmp_path)
    asyncio.run(run_project(project, store))
    assert project.run.status == "completed" and project.results
    results = [row.model_dump() for row in project.results]
    extraction = project.analysis.stages["reference_extraction"].model_copy(deep=True)
    appendix = project.documents[0].model_copy(update={"id": "appendix", "name": "Anhang.txt"})
    project.documents.append(appendix)
    model.replies[appendix.id] = ["{"] * 4
    model.tasks.clear()
    asyncio.run(run_project(project, store))

    assert project.run.status == "failed" and appendix.name in project.run.error
    assert "JSON" in project.run.error and "Verbindung" not in project.run.error
    assert {kind for kind, _ in model.tasks} == {"document_structuring"}
    assert [row.model_dump() for row in project.results] == results
    assert project.analysis.stages["reference_extraction"] == extraction
    [issue] = open_issues(project)
    assert issue.document_id == appendix.id and issue.reason in project.run.error


def test_rejected_partition_uses_fallback_before_completion_retry(tmp_path, project, model):
    reference = project.documents[0]
    reply = {
        "complete": True,
        "groups": [{"topic": "T", "role": "content", "primary_ids": ["bad"]}],
    }
    model.replies[reference.id] = [reply] * 4
    asyncio.run(run_project(project, ProjectStore(tmp_path)))

    plan = project.analysis.document_plans[reference.id]
    assert REJECTED_ELEMENT in plan.uncertainties and plan.groups[0].role == "uncertain"
    assert project.run.status == "completed_with_warnings" and project.results
    assert model.tasks[:3] == [
        ("document_structuring", reference.id),
        ("document_structuring", reference.id),  # field correction
        ("reference", None),
    ]
    [issue] = open_issues(project)
    assert issue.unit_key == reference.id + ":rejected-structure"
