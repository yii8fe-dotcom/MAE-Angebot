"""Offline SDK conversation tests: no provider access, real pipeline/storage code."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.catalogue_comparison import (
    compare_catalogue,
    plan_packets,
    run_catalogue_comparison,
)
from app.application.analysis.pipeline.document_structure import (
    SourceBundle,
    source_units,
    structure_payload,
)
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.pipeline.offer_parts import offer_projection
from app.application.analysis.pipeline.pipeline_stages import run_stage
from app.application.analysis.retrieval import validate_citations
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import SourceCitation
from app.domain.model_policy import resolve_budgets
from app.domain.models import Document, DocumentImage, Project, Requirement, Run, Section, Supplier
from app.domain.processing_issues import open_issues
from app.infrastructure.work_pool import PauseRequested


def project_fixture(count=100, suppliers=1):
    reference = Document(
        id="reference",
        name="reference.docx",
        kind="reference",
        sha256="ref",
        size=10,
        sections=[
            Section(id="ref-section", label="Reference", text="REFERENCE_ONLY_SECRET: target ten.")
        ],
    )
    docs = [
        Document(
            id=f"offer-{s}",
            name=f"Offer {s}.docx",
            kind="offer",
            sha256=f"offer-{s}",
            size=10,
            sections=[Section(id="s1", label="Offer", text="Yes. Installation included.")],
        )
        for s in range(suppliers)
    ]
    requirements = [
        Requirement(
            id=f"r{i:03d}",
            title=f"Requirement {i}",
            text="Installation must be included.",
            source="reference",
            criterion_ids=["c1", "c2"],
        )
        for i in range(count)
    ]
    project = Project(
        name="Offline batching",
        is_demo=False,
        documents=[reference, *docs],
        requirements=requirements,
        suppliers=[
            Supplier(id=f"supplier-{s}", name=f"Supplier {s}", document_id=d.id)
            for s, d in enumerate(docs)
        ],
        run=Run(
            mode="copilot",
            model="offline-model",
            reasoning_effort="high",
            status="running",
            analysis_mode="catalogue_batched",
            text_concurrency=3,
            **resolve_budgets(
                {"context_tokens": 328000, "max_prompt_tokens": 200000, "max_output_tokens": 128000}
            ),
        ),
    )
    project.analysis.execution_mode = "catalogue_batched"
    project.analysis.comparison_plan = plan_packets(project)
    return project


class FakeSession:
    def __init__(self, owner, options):
        self.owner, self.options = owner, options
        self.session_id = f"session-{len(owner.sessions)}"
        self.requests = []
        self.documents = None
        self.disconnected = self.aborted = False

    async def send_and_wait(self, prompt, timeout):
        assert timeout == 600
        request = json.loads(prompt)
        self.requests.append(request)
        self.owner.calls.append((self, request))
        payload = request["source_data"]
        if "offer_documents" in payload:
            self.documents = payload["offer_documents"]
        assert self.documents
        assert all("criterion_ids" not in r for r in payload.get("requirements", []))
        self.owner.active += 1
        self.owner.peak = max(self.owner.active, self.owner.peak)
        try:
            await asyncio.sleep(0)
            doc = self.documents[0]
            section = doc["sections"][0]
            rows = [
                {
                    "requirement_id": r["id"],
                    "complete": True,
                    "status": "fulfilled",
                    "rationale": "Die Montage ist enthalten.",
                    "evidence": [
                        {
                            "document_id": doc["document_id"],
                            "section_id": section["id"],
                            "quote": "Yes." if "Yes." in section["text"] else section["text"],
                        }
                    ],
                }
                for r in payload.get("requirements", [])
            ]
            response = {"results": rows}
            if request["task"] == "criterion_evidence":
                response = {
                    "entries": [
                        {
                            "criterion_id": c["id"],
                            "fact": "Keine Aussage im Angebot",
                            "evidence": [],
                        }
                        for c in payload["criteria"]
                    ]
                }
            if self.owner.behavior:
                response = await self.owner.behavior(self, request, response)
            content = response if isinstance(response, str) else json.dumps(response)
            if self.owner.telemetry:
                self.options["on_event"](
                    SimpleNamespace(
                        type=SimpleNamespace(value="assistant.usage"),
                        data=SimpleNamespace(
                            model="offline-model",
                            reasoning_effort="high",
                            input_tokens=2000,
                            output_tokens=200,
                            reasoning_tokens=50,
                            cache_read_tokens=1500 if len(self.requests) > 1 else 0,
                            cache_write_tokens=2000 if len(self.requests) == 1 else 0,
                            finish_reason="stop",
                        ),
                    )
                )
            return SimpleNamespace(data=SimpleNamespace(content=content))
        finally:
            self.owner.active -= 1

    async def abort(self):
        self.aborted = True

    async def disconnect(self):
        self.disconnected = True


class FakeClient:
    def __init__(self, behavior=None, telemetry=True):
        self.sessions, self.calls = [], []
        self.behavior, self.telemetry = behavior, telemetry
        self.active = self.peak = 0

    async def create_session(self, **options):
        assert options["infinite_sessions"] == {"enabled": False}
        assert options["available_tools"] == []
        assert options["model"] == "offline-model"
        session = FakeSession(self, options)
        self.sessions.append(session)
        return session


def execute(project, client, store):
    store.save(project)
    return asyncio.run(compare_catalogue(project, StructuredTaskRunner(project, client, store)))


def test_vision_projection_preserves_sources_and_verbatim_table_citations():
    document = project_fixture(1).documents[1]
    document.sha256 = "a" * 64
    document.reader = "copilot_vision"
    section = document.sections[0]
    section.text = "| Wert |\n|---|\n| Öl 5 °C |"
    section.page_number = 1
    section.reader_metadata = {
        key: "b" * 64
        for key in ("document_sha256", "prompt_sha256", "image_sha256", "output_schema_sha256")
    }
    section.reading_attempts = [{"model": "reader"}]
    before = document.model_dump()
    assert offer_projection([document]) == [
        {
            "document_id": document.id,
            "name": document.name,
            "sections": [
                {"id": section.id, "label": section.label, "text": section.text, "page_number": 1}
            ],
        }
    ]
    units = source_units(document)
    fragment = units[section.id]
    source = SourceBundle("bundle", "", "content", [fragment]).payload()["source_fragments"][0]
    plan = structure_payload(document, units)
    assert plan["elements"] == [{**source, "id": "e1"}]
    assert "document_sha256" not in plan
    assert source["provenance"] == {
        "page_number": 1,
        "table_context": fragment.provenance["table_context"],
    }
    assert source["text"] == section.text and source["id"] == fragment.id
    assert fragment.provenance["reader_metadata"] == section.reader_metadata
    citation = SourceCitation(
        document_id=source["document_id"], section_id=source["section_id"], quote="Öl 5 °C"
    )
    validate_citations([citation], [fragment])
    with pytest.raises(ValueError):
        validate_citations([citation.model_copy(update={"quote": "Öl 9 °C"})], [fragment])
    assert document.model_dump() == before


def test_word_projection_keeps_table_positions_image_sources_and_open_status():
    document = project_fixture(1).documents[1]
    document.images = [
        DocumentImage(
            id="im",
            section_id="im",
            source_part="word",
            status="completed",
            transcription="30 kW",
            description="Typenschild",
        ),
        DocumentImage(
            id="open", section_id="open", source_part="word", status="unsupported", reason="WMF"
        ),
    ]
    document.sections = [
        Section(
            id="t",
            kind="table",
            label="Tabelle",
            text="",
            blocks=[{"headers": ["", "Leistung"], "rows": [{"index": 0, "cells": ["", "im"]}]}],
        ),
        Section(
            id="im",
            kind="image",
            parent_id="t",
            label="Bild",
            text="30 kW",
            blocks=[
                {"type": "image_reference", "sha256": "a" * 64, "reading_fingerprint": "b" * 64},
                {
                    "type": "visual_reading",
                    "transcription_is_model_generated": True,
                    "description": "Typenschild",
                    "uncertainties": ["unscharf"],
                },
            ],
        ),
        Section(
            id="desc",
            kind="visual_description",
            parent_id="im",
            label="Beschreibung",
            text="Typenschild",
        ),
    ]
    document.warnings = ["Konvertierung offen"]
    (data,) = offer_projection([document])
    assert data["read_complete"] is False and "content_warning" not in data
    assert data["import_warnings"] == document.warnings
    assert data["images"] == [
        {"id": "open", "section_id": "open", "status": "unsupported", "reason": "WMF"}
    ]
    assert data["sections"][0]["blocks"] == document.sections[0].blocks
    assert data["sections"][1]["blocks"] == [
        {"type": "image_reference"},
        {
            "type": "visual_reading",
            "transcription_is_model_generated": True,
            "uncertainties": ["unscharf"],
        },
    ]
    assert data["sections"][2]["kind"] == "visual_description"
    assert all(json.dumps(data).count(text) == 1 for text in ("30 kW", "Typenschild"))
    document.sections = document.sections[:1]
    image = offer_projection([document])[0]["images"][0]
    assert image["transcription"] == "30 kW" and image["description"] == "Typenschild"


@pytest.mark.parametrize(
    ("count", "suppliers", "calls", "sessions"),
    [(101, 1, 11, 1), (300, 3, 90, 3), (7, 1, 1, 1)],
)
def test_session_limits_and_independent_supplier_context(
    tmp_path, count, suppliers, calls, sessions
):
    project, client, store = project_fixture(count, suppliers), FakeClient(), ProjectStore(tmp_path)
    assert execute(project, client, store)
    assert len(project.results) == count * suppliers
    assert len(client.calls) == calls and len(client.sessions) == sessions
    assert not open_issues(project)
    assert client.peak <= 3
    for session in client.sessions:
        assert list(session.requests[0]) == [
            "task",
            "instruction",
            "output_schema",
            "source_data",
            "max_output_tokens",
        ]
        assert "offer_documents" in session.requests[0]["source_data"]
        assert all("offer_documents" not in r["source_data"] for r in session.requests[1:])
        assert session.disconnected
        assert (
            len({r["id"] for call in session.requests for r in call["source_data"]["requirements"]})
            <= project.run.comparison_session_limit
        )
        assert all("REFERENCE_ONLY_SECRET" not in json.dumps(r) for r in session.requests)
    fresh = ProjectStore(tmp_path).get(project.id)
    assert len(fresh.results) == count * suppliers
    assert all(s.status == "closed" for s in fresh.analysis.comparison_sessions.values())
    resumed = FakeClient()
    execute(fresh, resumed, store)
    assert resumed.calls == []


def test_one_bad_row_keeps_nine_and_repairs_only_that_id(tmp_path):
    project, store = project_fixture(20), ProjectStore(tmp_path)
    observed = []

    async def behavior(session, request, response):
        if len(session.owner.calls) == 1:
            response["results"][4]["evidence"][0]["quote"] = "Invented."
        elif request["task"] == "comparison_batch_correction":
            observed.append(len(ProjectStore(tmp_path).get(project.id).results))
            assert [r["id"] for r in request["source_data"]["requirements"]] == ["r004"]
            assert request["source_data"]["validation_errors"][0]["field"]
        return response

    client = FakeClient(behavior)
    execute(project, client, store)
    assert observed == [9]
    assert len(client.calls) == 3 and len(client.sessions) == 1
    assert len(project.results) == 20 and not open_issues(project)
    assert len(next(iter(project.analysis.comparison_sessions.values())).requirement_ids) == 20


def test_repeated_invalid_row_and_unclear_target_do_not_abort(tmp_path):
    project = project_fixture(20)

    async def behavior(session, request, response):
        for row in response["results"]:
            if row["requirement_id"] == "r002":
                row["status"] = "invented-status"
            if row["requirement_id"] == "r003":
                row.update(
                    status=None,
                    requirement_issue="The required interface is not defined.",
                    evidence=[],
                )
            if row["requirement_id"] == "r004":
                row.update(status="not_evidenced", evidence=[])
        return response

    client, store = FakeClient(behavior), ProjectStore(tmp_path)
    execute(project, client, store)
    assert len(project.results) == 19
    assert {i.requirement_id for i in open_issues(project, include_warnings=True)} == {"r002"}
    unclear = next(r for r in project.results if r.requirement_id == "r003")
    assert unclear.status == "not_evidenced" and not unclear.evidence
    assert "interface is not defined" in unclear.clarification
    assert next(r for r in project.results if r.requirement_id == "r004").status == "not_evidenced"
    assert len(client.calls) == 3


def test_pause_resume_does_not_replay_completed_rows(tmp_path):
    project, store = project_fixture(30), ProjectStore(tmp_path)

    async def behavior(session, request, response):
        project.run.pause_requested = True
        return response

    client = FakeClient(behavior)
    with pytest.raises(PauseRequested):
        execute(project, client, store)
    assert len(project.results) == 10
    assert client.sessions[0].disconnected
    resumed = ProjectStore(tmp_path)
    current = resumed.get(project.id)
    current.run.pause_requested = False
    current.run.status = "running"
    next_client = FakeClient()
    execute(current, next_client, resumed)
    assert len(current.results) == 30 and len(next_client.calls) == 2
    assert next_client.calls[0][1]["source_data"]["requirements"][0]["id"] == "r010"
    assert "offer_documents" in next_client.calls[0][1]["source_data"]


def test_unknown_cache_is_not_zero_or_hit(tmp_path):
    project, client = project_fixture(10), FakeClient(telemetry=False)
    execute(project, client, ProjectStore(tmp_path))
    assert all(j.cache_read_tokens is None for j in project.analysis.jobs.values())


def test_deterministic_plan_orders_first_assignments_and_partitions_the_catalogue():
    from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project

    project = project_fixture(8)
    project.matrix = fixture_project(matrix=True).matrix
    project.run.comparison_batch_size = 2
    memberships = [
        [],
        ["c-other", "c-takt"],
        ["c-takt"],
        ["c-other"],
        ["c-takt", "c-other"],
        [],
        ["c-takt"],
        ["c-other"],
    ]
    for r, ids in zip(project.requirements, memberships, strict=True):
        r.criterion_ids = ids
    plan = plan_packets(project)
    assert plan == plan_packets(project)
    assert [p.requirement_ids for p in plan.packets] == [
        ["r002", "r004"],
        ["r006"],
        ["r001", "r003"],
        ["r007"],
        ["r000", "r005"],
    ]


def test_comparison_reuses_each_supplier_requirement_pair(tmp_path):
    project, store = project_fixture(40, 3), ProjectStore(tmp_path)
    store.save(project)

    def compare():
        client = FakeClient()
        runner = StructuredTaskRunner(project, client, store)
        asyncio.run(run_catalogue_comparison(project, runner, run_stage, lambda *_: {}))
        return [
            (
                session.requests[0]["source_data"]["supplier_id"],
                [r["id"] for r in request["source_data"]["requirements"]],
            )
            for session, request in client.calls
        ]

    assert len(compare()) == 12
    stage = project.analysis.stages["comparison"]
    project.suppliers[0].internal_notes = "Nur für die Punkte relevant."
    assert compare() == []
    assert project.analysis.stages["comparison"] == stage
    project.requirements[2].criterion_ids = ["c2"]
    assert compare() == []
    project.documents[1].sections[0].reader_metadata["model"] = "another-reader"
    project.suppliers[0].name = "Neuer Anzeigename"
    project.run.comparison_batch_size = 8
    project.run.comparison_session_limit = 50
    project.run.requested_input_tokens = project.run.job_input_tokens = 100000
    assert compare() == []
    assert project.analysis.stages["comparison"] == stage

    project.requirements.append(project.requirements[0].model_copy(update={"id": "added"}))
    assert sorted(compare()) == [(s.id, ["added"]) for s in project.suppliers]
    project.requirements[0].text += " Provide installation within one week."
    assert sorted(compare()) == [(s.id, ["r000"]) for s in project.suppliers]

    # A new capture of the same file can change a judgment even if the cited quote survives.
    project.documents[2].sections[0].text += " Installation requires a paid option."
    calls = compare()
    assert {supplier for supplier, _ in calls} == {"supplier-1"}
    assert sorted(r for _, ids in calls for r in ids) == sorted(r.id for r in project.requirements)
    assert len(project.results) == 41 * 3


def test_complete_pipeline_skips_offer_indexing_and_reuses_checkpoints(tmp_path):
    from tests.application.analysis.pipeline.test_evidence_pipeline import (
        FakeModel,
        fixture_project,
    )

    project = fixture_project(matrix=True)
    project.run.model = "offline-model"
    project.run.analysis_mode = "catalogue_batched"
    for key, value in resolve_budgets(
        {"context_tokens": 328000, "max_output_tokens": 128000}
    ).items():
        setattr(project.run, key, value)
    project.run.budget_strategy = "calibrated-v2"
    preparation = FakeModel()

    class PipelineClient(FakeClient):
        async def run_structured_task(self, kind, payload, schema, model):
            assert kind != "comparison_planning"
            return await preparation.run_structured_task(kind, payload, schema, model)

    client, store = PipelineClient(), ProjectStore(tmp_path)
    store.save(project)
    assert asyncio.run(run_evidence_pipeline(project, client, store))
    assert len(project.results) == len(project.requirements)
    assert "comparison_planning" in project.analysis.stages
    assert set(project.analysis.document_plans) == {"ref"}
    assert not any(
        kind
        in {
            "claim_extraction",
            "claim_routing",
            "positive_safety",
            "comparison",
            "comparison_resolution",
        }
        for kind, _, _ in preparation.calls
    )
    assert not open_issues(project)
    before = len(client.calls), len(preparation.calls)
    assert asyncio.run(run_evidence_pipeline(project, client, store))
    assert (len(client.calls), len(preparation.calls)) == before


def test_scoring_contains_no_reference_blocks_but_retains_relative_rule():
    from app.application.evaluation.scoring import PointResponse, _payload, _validate_proposals
    from tests.application.evaluation.test_scoring import project_fixture as scoring_fixture

    project = scoring_fixture()
    project.run.analysis_mode = "catalogue_batched"
    reference_ids = {d.id for d in project.documents if d.kind == "reference"}
    for doc in project.documents:
        if doc.kind == "reference":
            for section in doc.sections:
                section.text += " REFERENCE_ONLY_SECRET"
    payload = _payload(project, project.matrix.criteria[0])
    assert "REFERENCE_ONLY_SECRET" not in json.dumps(payload)
    assert not any(s["document_id"] in reference_ids for s in payload["source_fragments"])
    assert all("evidence" not in r for r in payload["requirements"])
    response = PointResponse(
        complete=True,
        scores=[
            {"supplier_id": "a", "points": 9, "rationale": "A"},
            {"supplier_id": "b", "points": 7, "rationale": "B"},
        ],
    )
    with pytest.raises(ValueError, match="10"):
        _validate_proposals(response, payload)


def test_budget_rotation_uses_reported_history_not_only_followup(tmp_path):
    project = project_fixture(20)
    # Comparison sessions use the model's full input limit, not the packet cap.
    full = StructuredTaskRunner(project, None, ProjectStore(tmp_path)).full_budget
    reported_input = full.input_tokens - 10_000

    async def behavior(session, request, response):
        session.options["on_event"](
            SimpleNamespace(
                type="assistant.usage",
                data=SimpleNamespace(
                    model="offline-model",
                    reasoning_effort="high",
                    input_tokens=reported_input,
                    output_tokens=11000,
                    reasoning_tokens=100,
                    cache_read_tokens=0,
                ),
            )
        )
        return response

    client = FakeClient(behavior, telemetry=False)
    store = ProjectStore(tmp_path)
    execute(project, client, store)
    assert len(client.sessions) == 2
    assert len(project.results) == 20
    runner = StructuredTaskRunner(project, client, store)
    probe = "user:\n" + next(iter(project.analysis.jobs.values())).prompt
    assert runner.full_budget.check_input(probe) >= reported_input
    assert (
        next(iter(project.analysis.comparison_sessions.values())).close_reason == "context_budget"
    )


def test_bad_json_is_corrected_once_then_processing_continues(tmp_path):
    async def behavior(session, request, response):
        if request["source_data"]["requirements"][0]["id"] == "r000":
            return '{"results": ['
        return response

    project, client = project_fixture(20), FakeClient(behavior)
    execute(project, client, ProjectStore(tmp_path))
    assert len(client.calls) == 3
    assert len(project.results) == 10
    assert len(open_issues(project)) == 10


def test_duplicate_and_foreign_sources_are_repaired_without_repeating_valid_rows(tmp_path):
    async def behavior(session, request, response):
        if request["task"] == "comparison_batch":
            response["results"].append(dict(response["results"][1]))
            response["results"][2]["evidence"][0]["document_id"] = "reference"
        else:
            assert {r["id"] for r in request["source_data"]["requirements"]} == {"r001", "r002"}
        return response

    project, client = project_fixture(10), FakeClient(behavior)
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 10 and len(client.calls) == 2


def test_context_loss_restarts_with_original_offer_and_no_prior_answers(tmp_path):
    async def behavior(session, request, response):
        if len(session.owner.calls) == 1:
            session.options["on_event"](
                SimpleNamespace(type="session.truncation", data=SimpleNamespace())
            )
        return response

    project, client = project_fixture(10), FakeClient(behavior)
    execute(project, client, ProjectStore(tmp_path))
    assert len(client.sessions) == 2
    assert len(project.results) == 10
    assert client.sessions[0].aborted
    assert "offer_documents" in client.sessions[1].requests[0]["source_data"]
    assert "Die Montage ist enthalten." not in json.dumps(client.sessions[1].requests[0])


def test_partly_read_supplier_compares_available_sources_without_duplicate_notice(tmp_path):
    project, client = project_fixture(10, 2), FakeClient()
    project.documents[1].read_complete = False
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 20
    assert {r.supplier_id for r in project.results} == {"supplier-0", "supplier-1"}
    assert not open_issues(project, include_warnings=True) and project.analysis.offers_complete
    assert not any("unvollständig" in r.clarification for r in project.results)
    incomplete = next(
        call["source_data"]["offer_documents"][0]
        for _, call in client.calls
        if call["source_data"]["offer_documents"][0]["document_id"] == "offer-0"
    )
    assert incomplete["read_complete"] is False
    assert incomplete["sections"][0]["text"] == "Yes. Installation included."


def test_known_and_model_found_uncertainty_are_advisory_and_reusable(tmp_path):
    project, store = project_fixture(20), ProjectStore(tmp_path)
    project.requirements[0].comparison_uncertainty = "Die genaue Schnittstelle ist ungeklärt."

    async def behavior(session, request, response):
        for row in response["results"]:
            if row["requirement_id"] == "r001":
                row["requirement_issue"] = "Der Zielwert benötigt eine Rückfrage."
        return response

    client = FakeClient(behavior)
    execute(project, client, store)
    assert len(project.results) == 20 and len(client.calls) == 2
    assert client.calls[0][1]["source_data"]["requirements"][0]["comparison_uncertainty"]
    assert not open_issues(project, include_warnings=True)
    assert next(r for r in project.results if r.requirement_id == "r000").clarification == ""
    assert (
        "Zielwert" in next(r for r in project.results if r.requirement_id == "r001").clarification
    )
    assert all(r.status == "fulfilled" for r in project.results)
    resumed = FakeClient()
    execute(project, resumed, store)
    assert resumed.calls == []
    assert not open_issues(project, include_warnings=True)


def test_zero_readable_offer_records_open_pairs_without_fabricated_quotes(tmp_path):
    project, store = project_fixture(3, 2), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    project.documents[1].sections = []
    project.documents[1].read_complete = False
    resumed = FakeClient()
    execute(project, resumed, store)
    assert resumed.calls == []
    assert len(project.results) == 3
    assert {r.supplier_id for r in project.results} == {"supplier-1"}
    [issue] = open_issues(project, include_warnings=True)
    assert (issue.status, issue.supplier_id, issue.requirement_id) == (
        "blocked",
        "supplier-0",
        None,
    )
    from app.domain.project_view import comparison_progress

    assert comparison_progress(project)["open_pairs"] == 3


def test_altered_result_repeats_only_its_own_pair(tmp_path):
    project, store = project_fixture(10), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    project.results[0].evidence[0].quote = "Invented."
    client = FakeClient()
    execute(project, client, store)
    assert len(client.calls) == 1
    assert [r["id"] for r in client.calls[0][1]["source_data"]["requirements"]] == ["r000"]


def test_cancel_aborts_sdk_and_preserves_completed_packet(tmp_path):
    project, store = project_fixture(20), ProjectStore(tmp_path)

    async def scenario():
        started = asyncio.Event()

        async def behavior(session, request, response):
            if len(session.owner.calls) == 2:
                started.set()
                await asyncio.Event().wait()
            return response

        client = FakeClient(behavior)
        store.save(project)
        task = asyncio.create_task(
            compare_catalogue(project, StructuredTaskRunner(project, client, store))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.sessions[0].aborted and client.sessions[0].disconnected
        assert len(ProjectStore(tmp_path).get(project.id).results) == 10

    asyncio.run(scenario())


def test_changed_offer_invalidates_result_receipts(tmp_path):
    project, store = project_fixture(10), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    project.documents[1].sha256 = "changed"
    project.documents[1].revision += 1
    client = FakeClient()
    execute(project, client, store)
    assert len(client.calls) == 1 and len(project.results) == 10


def test_progress_separates_pairs_calls_corrections_and_unknown_cache(tmp_path):
    from app.domain.project_view import project_view

    project, client = project_fixture(20), FakeClient(telemetry=False)
    execute(project, client, ProjectStore(tmp_path))
    progress = project_view(project, summary=True)["analysis"]["comparison_progress"]
    assert progress["requirements_processed"] == progress["valid_results"] == 20
    assert progress["packets_processed"] == progress["calls_this_run"] == 2
    assert progress["sessions_this_run"] == 1
    assert progress["cache_read_tokens"] is None and progress["cache_unknown_calls"] == 2
