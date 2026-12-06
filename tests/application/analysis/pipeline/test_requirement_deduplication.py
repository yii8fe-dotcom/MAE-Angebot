"""Offline duplicate handling and real pipeline/checkpoint wiring, with scripted decisions."""

import asyncio
import json
from collections import Counter

import pytest
from pydantic import ValidationError

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.pipeline.requirement_deduplication import (
    PHASE,
    catalogue_payload,
    deduplicate_requirements,
    merge_duplicates,
    validate_duplicates,
)
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import (
    AtomicRequirementRecord,
    EvidenceState,
    RequirementDeduplicationResponse,
)
from app.domain.models import Result, Section
from app.domain.processing_issues import note_issue, open_issues
from app.domain.project_view import project_view
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project


def requirement(identifier, text, conditions=""):
    return AtomicRequirementRecord(
        id=identifier,
        title="E17",
        text=text,
        conditions=conditions,
        priority="Muss",
        evidence=[{"document_id": "ref", "section_id": identifier, "quote": text}],
    )


def catalogue():
    return [
        requirement("r1", "E17 muss eingehalten werden."),
        requirement("r2", "Die Einhaltung von E17 ist zwingend."),
        requirement("r3", "E17 muss eingehalten werden.", "Nur für Anlage B."),
        requirement("r4", "Die E17-Prüfung muss dokumentiert werden."),
    ]


def duplicates(keep="r1", duplicate_ids=None):
    return RequirementDeduplicationResponse(
        complete=True,
        groups=[
            {
                "keep_id": keep,
                "duplicate_ids": ["r2"] if duplicate_ids is None else duplicate_ids,
                "rationale": "Gleiche verbindliche E17-Pflicht ohne abweichende Bedingungen.",
            }
        ],
    )


def test_catalogue_only_merge_keeps_wording_conditions_sources_and_all_ids():
    raw = catalogue()
    before = [r.model_dump() for r in raw]
    payload = catalogue_payload(raw)
    assert set(payload) == {"requirements"}
    assert all(
        set(r) == {"id", "title", "text", "conditions", "priority", "comparison_uncertainty"}
        for r in payload["requirements"]
    )
    assert payload["requirements"][2]["conditions"] == "Nur für Anlage B."
    kept, id_map = merge_duplicates(raw, duplicates())
    assert id_map == {"r1": "r1", "r2": "r1", "r3": "r3", "r4": "r4"}
    assert [r.id for r in kept] == ["r1", "r3", "r4"]
    assert kept[0].model_dump(exclude={"evidence"}) == raw[0].model_dump(exclude={"evidence"})
    assert {e.section_id for e in kept[0].evidence} == {"r1", "r2"}
    assert [r.model_dump() for r in kept[1:]] == before[2:]
    assert [r.model_dump() for r in raw] == before
    kept[0].evidence[0].quote = "Changed copy"
    assert [r.model_dump() for r in raw] == before


@pytest.mark.parametrize(
    "response, field",
    [
        (duplicates("unknown"), ["groups", 0, "keep_id"]),
        (duplicates(duplicate_ids=["unknown"]), ["groups", 0, "duplicate_ids", 0]),
        (duplicates(duplicate_ids=["r1"]), ["groups", 0, "duplicate_ids", 0]),
        (duplicates(duplicate_ids=["r2", "r2"]), ["groups", 0, "duplicate_ids", 1]),
        (
            RequirementDeduplicationResponse(
                complete=True,
                groups=[
                    {"keep_id": "r1", "duplicate_ids": ["r2"], "rationale": "Gleich"},
                    {"keep_id": "r2", "duplicate_ids": ["r3"], "rationale": "Gleich"},
                ],
            ),
            ["groups", 1, "keep_id"],
        ),
    ],
)
def test_unknown_repeated_and_overlapping_ids_rejected_with_field_feedback(response, field):
    with pytest.raises(ValueError) as caught:
        validate_duplicates(response, catalogue())
    assert caught.value.validation_feedback[0]["field"] == field


def test_empty_groups_keep_everything_and_schema_forbids_rewriting():
    raw = catalogue()
    kept, id_map = merge_duplicates(raw, RequirementDeduplicationResponse(complete=True, groups=[]))
    assert [r.model_dump() for r in kept] == [r.model_dump() for r in raw]
    assert all(identifier == canonical for identifier, canonical in id_map.items())
    altered = duplicates().model_dump()
    altered["groups"][0]["text"] = "New invented obligation"
    with pytest.raises(ValidationError):
        RequirementDeduplicationResponse.model_validate(altered)
    legacy = EvidenceState.model_validate({"requirements": [r.model_dump() for r in raw]})
    assert legacy.extracted_requirements == [] and len(legacy.requirements) == 4


class DuplicateModel(FakeModel):
    def __init__(self, project=None, *, fail=False, pause=False):
        super().__init__(project)
        self.fail = fail
        self.pause = pause
        self.fix_next = False

    async def run_structured_task(self, kind, payload, schema, model):
        if kind == "reference":
            self.calls.append((kind, payload, model))
            fragment = payload["source_fragments"][0]
            return {
                "complete": True,
                "requirements": [
                    {
                        "title": "E17",
                        "text": fragment["text"],
                        "priority": "Muss",
                        "evidence": [
                            {
                                "document_id": fragment["document_id"],
                                "section_id": fragment["section_id"],
                                "quote": fragment["text"],
                            }
                        ],
                    }
                ],
            }
        if kind == PHASE:
            self.calls.append((kind, payload, model))
            rows = payload["requirements"]
            assert all(
                set(r)
                == {"id", "title", "text", "conditions", "priority", "comparison_uncertainty"}
                for r in rows
            )
            assert "source_fragments" not in payload and "documents" not in payload
            if self.fail or self.fix_next:
                self.fix_next = False
                return duplicates(keep="nonexistent").model_dump()
            if "_validation_retry" in payload:
                assert payload["_validation_retry"]["errors"][0]["field"] == [
                    "groups",
                    0,
                    "keep_id",
                ]
            if self.pause:
                self.project.run.pause_requested = True
                self.pause = False
            return duplicates(rows[0]["id"], [rows[1]["id"]]).model_dump()
        return await super().run_structured_task(kind, payload, schema, model)


def pipeline_project():
    project = fixture_project(matrix=True)
    project.matrix.mandatory = []
    project.documents[0].sections = [
        Section(id=r.id, label=r.id, text=r.text) for r in catalogue()[:2]
    ]
    return project


def test_pipeline_merges_before_mapping_compares_once_and_resumes_without_model_calls(tmp_path):
    async def scenario():
        project = pipeline_project()
        model, store = DuplicateModel(project), ProjectStore(tmp_path)
        originals = [d.model_dump() for d in project.documents]
        assert await run_evidence_pipeline(project, model, store)
        counts = Counter(kind for kind, _, _ in model.calls)
        assert counts["reference"] == 2 and counts[PHASE] == 1
        assert counts["mapping"] == counts["comparison"] == 1
        assert len(project.analysis.extracted_requirements) == 2
        assert (
            len(project.analysis.requirements)
            == len(project.requirements)
            == len(project.results)
            == 1
        )
        assert len(project.requirements[0].evidence) == 2
        assert project.analysis.metrics["merged_duplicates"] == 1
        assert list(project.analysis.stages).index(PHASE) < list(project.analysis.stages).index(
            "criterion_mapping"
        )
        assert project.analysis.stages[PHASE].status == "completed"
        assert [d.model_dump() for d in project.documents] == originals
        job = next(j for j in project.analysis.jobs.values() if j.kind == PHASE)
        assert job.model == project.run.model and job.task_version == PHASE + ":2"
        assert set(json.loads(job.prompt)["source_data"]) == {"requirements"}
        summary = project_view(project, True)["analysis"]
        assert not {"extracted_requirements", "requirement_duplicates", "requirement_id_map"} & set(
            summary
        )
        assert summary["metrics"]["merged_duplicates"] == 1
        restored_store = ProjectStore(tmp_path)
        restored = restored_store.get(project.id)
        assert restored.analysis.requirement_id_map == project.analysis.requirement_id_map
        assert len(restored.analysis.extracted_requirements) == 2
        assert await run_evidence_pipeline(restored, model, restored_store)
        assert Counter(kind for kind, _, _ in model.calls) == counts

    asyncio.run(scenario())


def test_invalid_duplicate_response_keeps_catalogue_and_pipeline_continues_then_repairs(tmp_path):
    async def scenario():
        project = pipeline_project()
        model, store = DuplicateModel(project, fail=True), ProjectStore(tmp_path)
        assert await run_evidence_pipeline(project, model, store)
        counts = Counter(kind for kind, _, _ in model.calls)
        assert counts[PHASE] == 2  # rejected response plus one field-specific correction
        assert counts["comparison"] == 2
        assert len(project.requirements) == len(project.results) == 2
        assert project.analysis.requirement_duplicates == []
        assert len(open_issues(project, PHASE)) == 1
        assert project.analysis.stages[PHASE].status == "partial"
        model.fail = False
        assert await run_evidence_pipeline(project, model, store)
        assert len(project.requirements) == len(project.results) == 1
        assert not open_issues(project, PHASE)
        assert project.analysis.stages[PHASE].status == "completed"
        assert Counter(k for k, _, _ in model.calls)["reference"] == counts["reference"]

    asyncio.run(scenario())


def test_one_correction_uses_same_catalogue_with_precise_feedback(tmp_path):
    async def scenario():
        project = fixture_project()
        project.analysis.extracted_requirements = catalogue()
        model = DuplicateModel()
        model.fix_next = True
        runner = StructuredTaskRunner(project, model, ProjectStore(tmp_path))
        assert await deduplicate_requirements(project, runner)
        assert len(model.calls) == 2 and len(project.analysis.requirements) == 3
        assert model.calls[0][1]["requirements"] == model.calls[1][1]["requirements"]
        assert not open_issues(project, PHASE)

    asyncio.run(scenario())


def test_actual_budget_overflow_keeps_catalogue_without_truncating_or_calling_model(tmp_path):
    async def scenario():
        project = fixture_project()
        project.analysis.extracted_requirements = catalogue()
        project.run.job_input_tokens = 100
        model = DuplicateModel()
        runner = StructuredTaskRunner(project, model, ProjectStore(tmp_path))
        assert await deduplicate_requirements(project, runner)
        assert model.calls == []
        assert len(project.analysis.requirements) == 4
        assert len(open_issues(project, PHASE)) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("count", [0, 1])
def test_no_model_work_when_fewer_than_two_entries(tmp_path, count):
    async def scenario():
        project = fixture_project()
        project.analysis.extracted_requirements = catalogue()[:count]
        model = DuplicateModel()
        assert await deduplicate_requirements(
            project, StructuredTaskRunner(project, model, ProjectStore(tmp_path))
        )
        assert model.calls == [] and len(project.analysis.requirements) == count

    asyncio.run(scenario())


def test_pause_after_dedup_job_resumes_it_from_disk_without_calling_again(tmp_path):
    async def scenario():
        project = pipeline_project()
        model, store = DuplicateModel(project, pause=True), ProjectStore(tmp_path)
        assert not await run_evidence_pipeline(project, model, store)
        assert project.run.status == "paused"
        assert any(
            j.kind == PHASE and j.status == "completed" for j in project.analysis.jobs.values()
        )
        assert not any(kind == "mapping" for kind, _, _ in model.calls)
        restored_store = ProjectStore(tmp_path)
        restored = restored_store.get(project.id)
        restored.run.pause_requested = False
        restored.run.status = "running"
        model.project = restored
        assert await run_evidence_pipeline(restored, model, restored_store)
        assert Counter(k for k, _, _ in model.calls)[PHASE] == 1
        assert len(restored.requirements) == len(restored.results) == 1

    asyncio.run(scenario())


def test_retired_duplicate_results_and_issues_do_not_survive_as_active_work(tmp_path):
    async def scenario():
        project = fixture_project()
        project.analysis.extracted_requirements = catalogue()
        project.results = [
            Result(
                requirement_id="r2",
                supplier_id="supplier",
                status="not_evidenced",
                rationale="Old result",
                evidence=[],
                mode="copilot",
                model="fixture",
            )
        ]
        note_issue(project, "comparison", "r2:supplier", requirement_id="r2", reason="Old failure")
        assert await deduplicate_requirements(
            project, StructuredTaskRunner(project, DuplicateModel(), ProjectStore(tmp_path))
        )
        assert project.results == [] and not open_issues(project)

    asyncio.run(scenario())
