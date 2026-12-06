"""Offline regression tests for the UTF-8 input ceiling and lossless packet planning."""

import asyncio
import json
from collections import Counter
from itertools import batched
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.criterion_mapping import map_requirements
from app.application.analysis.pipeline.document_structure import (
    SourceBundle,
    source_units,
    structure_document,
)
from app.application.analysis.pipeline.evidence_pipeline import _reference_pass
from app.application.analysis.prompts.prompt_registry import SYSTEM
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_prompts import FULL_CONTEXT_KINDS, TaskBudget, make_prompt
from app.application.evaluation.scoring import propose_scores
from app.application.ingestion.vision_reader import (
    WordImageReading,
    validate_word_reading,
    validated_visual,
)
from app.domain.evidence_models import ReferenceResponse
from app.domain.model_policy import resolve_budgets
from app.domain.models import Section
from app.domain.processing_issues import open_issues
from app.infrastructure.budgeting import MAX_CALL_INPUT_BYTES, BudgetExceededError
from tests.application.analysis.pipeline.test_catalogue_comparison import (
    FakeClient,
    execute,
    project_fixture,
)
from tests.application.analysis.pipeline.test_criterion_evidence import project_with_criteria
from tests.application.analysis.pipeline.test_criterion_mapping import atomic, candidates, unmapped
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel
from tests.application.analysis.pipeline.test_large_offers import PartClient


@pytest.mark.parametrize("strategy, tokens", [("calibrated-v2", 80_000), ("utf8-bound", 200_000)])
def test_packet_limit_counts_the_entire_encoded_prompt(strategy, tokens):
    limits = {
        "context_tokens": 1_050_000,
        "max_prompt_tokens": 922_000,
        "max_output_tokens": 128_000,
    }
    resolved = resolve_budgets(limits, requested_input=900_000, strategy=strategy)
    assert resolved["job_input_tokens"] == tokens
    assert resolved["provider_input_tokens"] == 922_000
    budget = TaskBudget(1_050_000, 900_000, 128_000, strategy=strategy)
    source = 'Ö🔥"\\' * 18_000
    prompt = make_prompt("reference", "Extract", {"original": source}, ReferenceResponse, budget)
    assert len((SYSTEM + prompt).encode()) <= MAX_CALL_INPUT_BYTES
    assert json.loads(prompt)["source_data"]["original"] == source
    with pytest.raises(BudgetExceededError):
        make_prompt("reference", "Extract", {"original": source * 2}, ReferenceResponse, budget)


def test_incomplete_windows_split_to_singletons_and_resume_without_repeating_rejections(tmp_path):
    project = project_fixture(1)
    document = project.documents[0]
    document.sections = [Section(id=f"s{i}", label=f"S{i}", text=f"Absatz {i}.") for i in range(4)]

    class Incomplete(FakeModel):
        async def run_structured_task(self, kind, payload, *args):
            answer = await super().run_structured_task(kind, payload, *args)
            if kind == "document_structuring":
                elements = payload["elements"]
                if len(elements) > 1 or (
                    elements[0]["section_id"] == "s0" and "_validation_retry" not in payload
                ):
                    answer["complete"] = False
            return answer

    model = Incomplete()
    runner = StructuredTaskRunner(project, model, ProjectStore(tmp_path))
    plan = asyncio.run(structure_document(document, runner))
    assert set(plan.spans) == {s.id for s in document.sections}
    windows = [p for kind, p, _ in model.calls if kind == "document_structuring"]
    assert [len(p["elements"]) for p in windows] == [4, 2, 1, 1, 1, 2, 1, 1]
    assert [p["elements"][0]["section_id"] for p in windows if "_validation_retry" in p] == ["s0"]
    assert sum(kind == "document_structure_boundary" for kind, _, _ in model.calls) == 3
    restored_store = ProjectStore(tmp_path)
    restored = restored_store.get(project.id)
    model.calls.clear()
    resumed = asyncio.run(
        structure_document(
            restored.documents[0], StructuredTaskRunner(restored, model, restored_store)
        )
    )
    assert resumed == plan and not model.calls


def test_70_page_reference_windows_seams_and_extraction_cover_every_original():
    project = project_fixture(1)
    document = project.documents[0]
    document.sections = [
        Section(id=f"s{i}", label=f"Seite {i}", text=f"Sollwert {i}. " + "Ü" * 15_700)
        for i in range(70)
    ]

    class Model(FakeModel):
        async def run_structured_task(self, kind, payload, *args):
            if kind != "reference":
                return await super().run_structured_task(kind, payload, *args)
            return {
                "complete": True,
                "requirements": [
                    {
                        "title": f["label"],
                        "text": f["label"],
                        "evidence": [
                            {
                                "document_id": document.id,
                                "section_id": f["section_id"],
                                "quote": f["text"].split(".")[0],
                            }
                        ],
                    }
                    for f in payload["source_fragments"]
                ],
            }

    runner = StructuredTaskRunner(project, Model(), SimpleNamespace(save=lambda _: None))
    plan = asyncio.run(structure_document(document, runner))
    jobs = project.analysis.jobs.values()
    windows = [j for j in jobs if j.kind == "document_structuring"]
    seams = [j for j in jobs if j.kind == "document_structure_boundary"]
    assert len(windows) == 12 and len(seams) == len(windows) - 1
    window_pages = [
        [e["section_id"] for e in json.loads(j.prompt)["source_data"]["elements"]] for j in windows
    ]
    assert [page for pages in window_pages for page in pages] == [s.id for s in document.sections]
    for i, job in enumerate(seams):
        pages = [e["section_id"] for e in json.loads(job.prompt)["source_data"]["elements"]]
        assert window_pages[i][-1] in pages and window_pages[i + 1][0] in pages
    # A single model-defined extraction group spanning the document also has to fit.
    units = list(source_units(document, plan.spans).values())
    asyncio.run(
        _reference_pass(project, runner, [SourceBundle("all", "Technik", "content", units)])
    )
    assert {r.title for r in project.analysis.extracted_requirements} == {
        s.label for s in document.sections
    }
    assert not open_issues(project)
    assert sum(j.kind == "reference" for j in jobs) == 16
    assert all(
        j.input_utf8_bytes == len((SYSTEM + j.prompt).encode()) <= MAX_CALL_INPUT_BYTES
        for j in jobs
    )


def test_mapping_packets_cover_every_candidate_with_a_separate_model(tmp_path):
    project = project_fixture(1)
    project.run.mapping_model = "offline-mapper"
    project.run.mapping_context_tokens = project.run.mapping_input_tokens = 500_000
    project.run.mapping_output_tokens = 32_000
    criteria = candidates(12)
    for candidate in criteria:
        candidate["explanation"] = "Ä" * 12_000

    class Mapper:
        async def run_structured_task(self, kind, payload, schema, model):
            assert model == "offline-mapper" and kind == "mapping"
            return {"complete": True, "rows": [unmapped(r["id"]) for r in payload["requirements"]]}

    runner = StructuredTaskRunner(project, Mapper(), ProjectStore(tmp_path), role="mapping")
    _, complete = asyncio.run(map_requirements(runner, [atomic()], criteria))
    jobs = list(project.analysis.jobs.values())
    assert complete == {"r"} and len(jobs) > 1
    assert all(j.input_utf8_bytes <= MAX_CALL_INPUT_BYTES for j in jobs)
    sent = [c for j in jobs for c in json.loads(j.prompt)["source_data"]["criteria"]]
    assert sorted(sent, key=lambda c: c["id"]) == sorted(criteria, key=lambda c: c["id"])


def test_400kb_offer_is_compared_whole_in_one_session_while_structuring_stays_capped(tmp_path):
    project = project_with_criteria()
    document = project.documents[1]
    document.sections = [
        Section(id=f"s{i}", label=f"Abschnitt {i}", text=f"Yes. Teil {i}. " + "Ö" * 19_990)
        for i in range(10)
    ]

    class Client(PartClient):
        async def run_structured_task(self, kind, payload, *args):
            if kind in {"document_structuring", "document_structure_boundary"}:
                return {
                    "complete": True,
                    "groups": [
                        {"topic": e["label"], "role": "content", "primary_ids": [e["id"]]}
                        for e in payload["elements"]
                    ],
                }
            return await super().run_structured_task(kind, payload, *args)

    def plan(payload):
        return {
            "complete": True,
            "parts": [
                {"block_ids": [b["id"] for b in group]} for group in batched(payload["blocks"], 4)
            ],
        }

    async def sheet(session, request, response):
        if request["task"] == "criterion_part_evidence":
            return {
                "entries": [
                    {
                        "criterion_id": c["id"],
                        "fact": "Keine Aussage in diesem Teil",
                        "evidence": [],
                    }
                    for c in request["source_data"]["criteria"]
                ]
            }
        return response

    store, client = ProjectStore(tmp_path), Client(sheet, plan=plan)
    assert execute(project, client, store)
    assert asyncio.run(propose_scores(project, client, store))
    assert not open_issues(project)
    jobs = list(project.analysis.jobs.values())
    counts = Counter(j.kind for j in jobs)
    # v0.1.10: the whole offer goes into one comparison session: no offer parts and
    # hence no structuring of the offer for a partition.
    assert not counts["offer_part_plan"] and not counts["comparison_part"]
    assert counts["comparison_batch"] and counts["criterion_evidence"]
    assert counts["criterion_scoring"] and project.matrix.scores
    assert all(
        0 < j.input_utf8_bytes <= MAX_CALL_INPUT_BYTES
        for j in jobs
        if j.kind not in FULL_CONTEXT_KINDS
    )
    assert any(
        j.kind == "comparison_batch" and j.input_utf8_bytes > MAX_CALL_INPUT_BYTES for j in jobs
    )
    sections = [s for session in client.sessions for d in session.documents for s in d["sections"]]
    assert len(sections) == len(document.sections)
    assert {s["id"]: s["text"] for s in sections} == {s.id: s.text for s in document.sections}
    assert project.results[0].evidence


def test_full_history_is_measured_without_double_escaping_and_not_packet_capped(tmp_path):
    project, client = project_fixture(30), FakeClient(telemetry=False)
    project.documents[1].sections[0].text += "ß" * 66_000
    for requirement in project.requirements:
        requirement.text += '"' * 1_350
    assert execute(project, client, ProjectStore(tmp_path))
    assert not open_issues(project) and len(project.results) == 30
    sessions = project.analysis.comparison_sessions.values()
    # Comparison sessions use the model's full input limit, so no rotation at 200 KB.
    assert len(sessions) == 1
    largest = 0
    for session in sessions:
        history = []
        for job_id in session.job_ids:
            job = project.analysis.jobs[job_id]
            history.append("user:\n" + job.prompt)
            assert job.input_utf8_bytes == len((SYSTEM + "\n".join(history)).encode())
            largest = max(largest, job.input_utf8_bytes)
            history.append("assistant:\n" + job.response_text)
    assert largest > MAX_CALL_INPUT_BYTES


def test_vision_correction_uses_the_original_image_after_an_oversized_rejected_answer(monkeypatch):
    original = bytes(MAX_CALL_INPUT_BYTES + 1)
    calls = []

    async def read(client, image, model, system, prompt, **options):
        assert image is original and len((system + prompt).encode()) <= MAX_CALL_INPUT_BYTES
        calls.append(prompt)
        if len(calls) == 1:
            return "Ö" * MAX_CALL_INPUT_BYTES
        return json.dumps(
            {
                "complete": True,
                "is_blank": False,
                "transcription": "10 mm",
                "description": "",
                "uncertainties": [],
            }
        )

    monkeypatch.setattr("app.application.ingestion.vision_reader.read_visual", read)
    result, _ = asyncio.run(
        validated_visual(
            None,
            original,
            "offline",
            "System",
            "Bild prüfen",
            WordImageReading,
            validate_word_reading,
        )
    )
    assert result.transcription == "10 mm"
    assert len(calls) == 2 and "json_invalid" in calls[1] and "rejected_answer" not in calls[1]
