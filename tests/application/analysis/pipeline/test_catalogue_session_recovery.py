"""Failure and audit integration of the SDK-backed path; all answers are simulated."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.adapters.inbound.api.analysis import prompt
from app.adapters.inbound.api.downloads import diagnostics
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.catalogue_comparison import requirement_payload
from app.application.analysis.pipeline.offer_parts import offer_projection
from app.application.analysis.tasks.comparison_sessions import SupplierConversation
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import ProviderTaskError
from app.domain.models import Run, StartRequest
from app.domain.processing_issues import open_issues
from app.domain.project_view import comparison_diagnostics
from tests.application.analysis.pipeline.test_catalogue_comparison import (
    FakeClient,
    execute,
    project_fixture,
)


def first_prompt_tokens(project, store, count):
    store.save(project)
    runner = StructuredTaskRunner(project, FakeClient(), store)
    conversation = SupplierConversation(
        runner, "supplier-0", offer_projection(project.documents[1:]), "test"
    )
    return conversation._prompt(
        [requirement_payload(r) for r in project.requirements[:count]], False, [], True
    )[1]


def test_full_local_history_rotates_even_without_provider_usage(tmp_path):
    project, store = project_fixture(20), ProjectStore(tmp_path)
    project.run.job_input_tokens = first_prompt_tokens(project, store, 10) + 500
    client = FakeClient(telemetry=False)
    execute(project, client, store)
    assert len(project.results) == 20 and len(client.sessions) == 2
    assert all(
        "offer_documents" in session.requests[0]["source_data"] for session in client.sessions
    )


def test_only_actual_budget_overflow_reduces_requirement_packet(tmp_path):
    project, store = project_fixture(10), ProjectStore(tmp_path)
    for requirement in project.requirements:
        requirement.text += " Explicit additional property." * 50
    full = first_prompt_tokens(project, store, 10)
    half = first_prompt_tokens(project, store, 5)
    project.run.job_input_tokens = (full + half) // 2
    client = FakeClient(telemetry=False)
    execute(project, client, store)
    assert len(project.results) == 10
    assert [len(request["source_data"]["requirements"]) for _, request in client.calls] == [5, 5]
    assert len(project.analysis.comparison_plan.packets) == 1


def test_auth_failure_stops_without_losing_saved_rows(tmp_path):
    async def behavior(session, request, response):
        if len(session.owner.calls) == 2:
            raise RuntimeError("401 authentication required")
        return response

    project, store, client = project_fixture(20), ProjectStore(tmp_path), FakeClient(behavior)
    with pytest.raises(ProviderTaskError) as caught:
        execute(project, client, store)
    assert caught.value.provider_failure_reason == "auth"
    assert not caught.value.recoverable_for_item
    assert len(store.get(project.id).results) == 10 and len(client.calls) == 2
    assert all(s.disconnected for s in client.sessions)


def test_transport_retry_uses_fresh_original_context(tmp_path, monkeypatch):
    async def behavior(session, request, response):
        if len(session.owner.calls) == 1:
            raise ConnectionError("connection reset")
        return response

    monkeypatch.setattr(
        "app.application.analysis.tasks.comparison_sessions.retry_delay", lambda *_: 0
    )
    project, client = project_fixture(20), FakeClient(behavior)
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 20 and len(client.calls) == 3 and len(client.sessions) == 2
    assert client.sessions[0].aborted and client.sessions[0].disconnected
    assert "offer_documents" in client.sessions[1].requests[0]["source_data"]
    assert len(next(iter(project.analysis.comparison_sessions.values())).requirement_ids) == 10


def test_any_reported_model_change_is_fatal_even_if_later_usage_matches(tmp_path):
    async def behavior(session, request, response):
        session.options["on_event"](
            SimpleNamespace(type="assistant.usage", data=SimpleNamespace(model="other-model"))
        )
        return response

    project, client = project_fixture(10), FakeClient(behavior)
    with pytest.raises(ProviderTaskError, match="Modellkonfiguration"):
        execute(project, client, ProjectStore(tmp_path))
    assert not project.results and len(client.calls) == 1
    assert all(s.options["model"] == "offline-model" for s in client.sessions)


def test_storage_failure_does_not_turn_uncommitted_rows_into_resume_cache(tmp_path, monkeypatch):
    project, store = project_fixture(20), ProjectStore(tmp_path)
    original = store.save
    checkpoints = []

    async def one_bad_row(session, request, response):
        if len(session.owner.calls) == 2:
            response["results"][0]["evidence"][0]["quote"] = "Invented."
        return response

    def save(current):
        checkpoints.append(len(current.results))
        if len(current.results) == 19:
            assert len(open_issues(current, "comparison")) == 1
            raise OSError("Simulated storage failure")
        return original(current)

    monkeypatch.setattr(store, "save", save)
    with pytest.raises(OSError, match="storage failure"):
        execute(project, FakeClient(one_bad_row), store)
    assert set(checkpoints) == {0, 10, 19}
    restored_store = ProjectStore(tmp_path)
    restored = restored_store.get(project.id)
    for current in (project, restored):
        assert len(current.results) == len(current.analysis.comparison_receipts) == 10
        assert set(current.analysis.condition_plans) == {r.requirement_id for r in current.results}
        assert not open_issues(current)
    restored.run.status = "running"
    client = FakeClient()
    execute(restored, client, restored_store)
    assert len(restored.results) == 20
    assert len(client.calls) == 1
    assert len(client.calls[0][1]["source_data"]["requirements"]) == 10


def test_diagnostic_and_prompt_exports_distinguish_text_and_telemetry(tmp_path):
    project, store = project_fixture(20), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(store=store)))
    exported = json.loads(diagnostics(project.id, request).body)
    audit = exported["catalogue_comparison"]
    assert audit == comparison_diagnostics(project)
    assert len(audit["calls"]) == 2 and len(audit["sessions"]) == 1
    assert audit["calls"][0]["response_tokens"] == 150
    assert all("prompt" not in call and "response_text" not in call for call in audit["calls"])
    assert "Installation included" not in json.dumps(exported)
    trace = prompt(project.id, "r010", "supplier-0", request)
    assert [m["role"] for m in trace["sessions"][0]["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert "Installation included" in trace["prompt"]
    assert "REFERENCE_ONLY_SECRET" not in trace["prompt"]
    assert "offer_documents" not in trace["sessions"][0]["messages"][2]["content"]


def test_versioned_new_default_has_no_fixed_response_ceiling():
    request = StartRequest(mode="copilot", model="selected-model", consent=True)
    assert request.analysis_mode == "catalogue_batched"
    assert (request.comparison_batch_size, request.comparison_session_limit) == (10, 1000)
    assert request.comparison_policy == "ten-by-hundred-v1"
    assert request.output_tokens is request.job_input_tokens is None


@pytest.mark.parametrize("limit", [10, 1000])
def test_session_rotates_only_on_next_distinct_requirement(tmp_path, limit):
    async def scenario():
        project, client = project_fixture(1), FakeClient(telemetry=False)
        project.run.comparison_session_limit = limit
        runner = StructuredTaskRunner(project, client, ProjectStore(tmp_path))
        conversation = SupplierConversation(
            runner, "supplier-0", offer_projection(project.documents[1:]), "test"
        )
        await conversation.request([{"id": "first"}])
        receipt = conversation.receipt
        receipt.requirement_ids.extend(str(i) for i in range(limit - 1))
        repeat = await conversation.request([{"id": "first"}], correction=True)
        assert repeat.session_id == receipt.id
        fresh = await conversation.request([{"id": "new"}])
        assert receipt.close_reason == "requirement_limit" and fresh.session_id != receipt.id
        await conversation.close()

    asyncio.run(scenario())
    for model, options in ((StartRequest, {"mode": "copilot"}), (Run, {})):
        with pytest.raises(ValidationError):
            model(**options, comparison_session_limit=1001)


def test_newly_incomplete_offer_cannot_keep_stale_valid_results(tmp_path):
    project, store = project_fixture(10, 2), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    project.documents[1].read_complete = False
    client = FakeClient()
    execute(project, client, store)
    assert len(client.calls) == 1
    assert len(project.results) == 20
    assert not open_issues(project, include_warnings=True)
    assert not any("unvollständig" in r.clarification for r in project.results)


def test_excel_export_contains_packet_session_and_call_provenance(tmp_path):
    from io import BytesIO

    from openpyxl import load_workbook

    from app.adapters.outbound.reporting.exports import export_workbook

    project = project_fixture(10)
    execute(project, FakeClient(), ProjectStore(tmp_path))
    book = load_workbook(BytesIO(export_workbook(project)))
    rows = list(book["Versionen und offene Punkte"].values)
    labels = {row[0] for row in rows}
    assert {
        "Vergleichskonfiguration",
        "Vergleichspaket",
        "Lieferanten-Session",
        "Session-Aufruf",
    } <= labels
    assert "Auftragsbudgets" in book.sheetnames


def test_corrective_feedback_is_english_and_targeted(tmp_path):
    async def behavior(session, request, response):
        if request["task"] == "comparison_batch":
            response["results"][0]["evidence"][0]["quote"] = "not original"
        else:
            errors = request["source_data"]["validation_errors"]
            assert len(errors) == 1 and errors[0]["requirement_id"] == "r000"
            assert errors[0]["reason"].startswith(
                "The quote must be a nonempty contiguous original"
            )
        return response

    project, client = project_fixture(10), FakeClient(behavior)
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 10


@pytest.mark.parametrize("needs_correction", [False, True])
def test_diagnostic_jobs_end_after_row_validation(tmp_path, needs_correction):
    from app.infrastructure.diagnostics.diagnostics import diagnostic_run, export_diagnostics

    async def behavior(session, request, response):
        if needs_correction and len(session.owner.calls) == 1:
            response["results"][0]["evidence"][0]["quote"] = "Fabricated."
        return response

    project, client, store = project_fixture(20), FakeClient(behavior), ProjectStore(tmp_path)
    with diagnostic_run(tmp_path, project.id, project.run.id):
        execute(project, client, store)
    report = export_diagnostics(tmp_path, project.id)
    run = report["runs"][0]
    assert run["jobs"]["completed_jobs"] == 2
    assert run["jobs"].get("unfinished_jobs", 0) == 0
    assert run["jobs"]["attempted_jobs"] == 2 + needs_correction
    assert run["jobs"]["failure_fraction"]["numerator"] == int(needs_correction)
    assert run["jobs"]["failure_fraction"]["denominator"] == 2 + needs_correction
    assert len(run["call_timelines"]) == 2 + needs_correction
    assert "Fabricated" not in json.dumps(report)
