"""A hard reading window, seam or rejected answer must not drop a whole document.

Regressions found in the app-wide review: structuring failures removed the entire
document plan (a reference then yielded no requirements, an offer no content), and
batched runs without a catalogue mapped extracted requirements against themselves.
"""

import asyncio

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.document_structure import (
    REJECTED_ELEMENT,
    UNCHECKED_SEAM,
    structure_documents,
)
from app.application.analysis.pipeline.evidence_pipeline import (
    _map_requirements,
    explicit_catalogue,
)
from app.application.analysis.pipeline.requirement_deduplication import deduplicate_requirements
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import AtomicRequirementRecord, SourceCitation
from app.domain.models import Result, Section
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project

PARAGRAPH = "Die Anlage muss die Taktzeit einhalten. " * 10 + "\n\n"


def structure(tmp_path, sections, model_class=FakeModel, **budget):
    project, store = fixture_project(), ProjectStore(tmp_path)
    reference = project.documents[0]
    reference.sections = sections
    for key, value in budget.items():
        setattr(project.run, key, value)
    store.save(project)
    model = model_class(project)
    asyncio.run(
        structure_documents(project, StructuredTaskRunner(project, model, store), [reference])
    )
    return project, reference, model


def test_offer_structure_preserves_reference_coverage(tmp_path):
    project, reference, model = structure(tmp_path, [Section(id="a", label="A", text="Soll")])
    coverage = dict(project.analysis.coverage)
    offer = next(d for d in project.documents if d.kind == "offer")
    store = ProjectStore(tmp_path)
    store.save(project)
    asyncio.run(structure_documents(project, StructuredTaskRunner(project, model, store), [offer]))
    assert coverage and all(project.analysis.coverage[k] == v for k, v in coverage.items())
    assert {v.document_id for v in project.analysis.coverage.values()} == {reference.id, offer.id}


def primary_ids(plan):
    return [i for group in plan.groups for i in group.primary_ids]


def test_seam_that_never_fits_keeps_both_windows_and_marks_the_transition(tmp_path):
    sections = [
        Section(id="a", label="A", text=PARAGRAPH * 15),
        Section(id="b", label="B", text=PARAGRAPH * 15),
    ]
    project, reference, _ = structure(
        tmp_path, sections, job_input_tokens=12_000, context_tokens=40_000, output_tokens=4000
    )
    plan = project.analysis.document_plans[reference.id]
    assert sorted(primary_ids(plan)) == sorted(plan.spans)
    assert UNCHECKED_SEAM in plan.uncertainties


def test_oversized_section_is_structured_in_parts_instead_of_dropped(tmp_path):
    sections = [
        Section(id="intro", label="Intro", text="Einleitung."),
        Section(id="big", label="Tabelle", text=PARAGRAPH * 40),
        Section(id="end", label="Ende", text="Schluss."),
    ]
    project, reference, _ = structure(
        tmp_path, sections, job_input_tokens=12_000, context_tokens=40_000, output_tokens=4000
    )
    assert reference.id in project.analysis.document_plans


def test_seam_output_overflow_narrows_the_seam_instead_of_failing(tmp_path):
    sections = [Section(id=f"s{i}", label=f"S{i}", text=f"Absatz {i} Text.") for i in range(20)]
    project, reference, model = structure(tmp_path, sections, output_tokens=1000)
    plan = project.analysis.document_plans[reference.id]
    assert len(primary_ids(plan)) == 20
    seams = [len(p["elements"]) for k, p, _ in model.calls if k == "document_structure_boundary"]
    assert seams and seams[-1] < 20


class ForgetfulModel(FakeModel):
    """Always omits section s9 from its partition, also in the correction round."""

    async def run_structured_task(self, kind, payload, schema, model):
        if kind == "document_structuring":
            self.calls.append((kind, payload, model))
            elements = payload["elements"]
            ids = [e["id"] for e in elements if e["section_id"] != "s9"]
            if not ids:
                return {
                    "complete": False,
                    "groups": [{"topic": "T", "role": "content", "primary_ids": ["e1"]}],
                }
            return {
                "complete": True,
                "groups": [{"topic": "T", "role": "content", "primary_ids": ids}],
                "global_context_ids": [],
            }
        return await super().run_structured_task(kind, payload, schema, model)


def test_rejected_window_is_narrowed_and_a_single_element_falls_back_visibly(tmp_path):
    sections = [Section(id=f"s{i}", label=f"S{i}", text=f"Absatz {i} " * 60) for i in range(30)]
    project, reference, _ = structure(tmp_path, sections, ForgetfulModel, job_input_tokens=12_000)
    plan = project.analysis.document_plans[reference.id]
    assert sorted(primary_ids(plan)) == sorted(plan.spans)
    assert REJECTED_ELEMENT in plan.uncertainties
    assert any(span["section_id"] == "s9" for span in plan.spans.values())


def test_batched_restart_does_not_map_extracted_requirements_against_themselves(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.requirements, project.catalog_requirements = [], []
        project.run.analysis_mode = "catalogue_batched"
        evidence = [SourceCitation(document_id="ref", section_id="p1", quote="Taktzeit")]
        project.analysis.requirements = [
            AtomicRequirementRecord(
                id=f"ref-{i}", title=f"T{i}", text=f"Regel {i}", evidence=evidence
            )
            for i in range(3)
        ]
        store.save(project)
        await _map_requirements(project, StructuredTaskRunner(project, FakeModel(project), store))
        assert [r.id for r in project.requirements] == ["ref-0", "ref-1", "ref-2"]
        # Engine start before the next run copies only the user's own catalogue.
        assert explicit_catalogue(project) == []
        project.catalog_requirements = explicit_catalogue(project)
        model = FakeModel(project)
        await _map_requirements(project, StructuredTaskRunner(project, model, store))
        assert not [k for k, *_ in model.calls if k == "mapping"]
        assert all(not a.criterion_ids for a in project.analysis.requirements)

    asyncio.run(scenario())


def test_merging_a_reviewed_requirement_leaves_a_visible_warning(tmp_path):
    class MergingModel(FakeModel):
        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "requirement_deduplication":
                return {
                    "complete": True,
                    "groups": [
                        {"keep_id": "ref-a", "duplicate_ids": ["ref-b"], "rationale": "Gleich."}
                    ],
                }
            return await super().run_structured_task(kind, payload, schema, model)

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        evidence = [SourceCitation(document_id="ref", section_id="p1", quote="Taktzeit")]
        project.analysis.extracted_requirements = [
            AtomicRequirementRecord(id=i, title="Taktzeit", text=f"Taktzeit {i}", evidence=evidence)
            for i in ("ref-a", "ref-b")
        ]
        project.results = [
            Result(
                requirement_id="ref-b",
                supplier_id="supplier",
                status="fulfilled",
                rationale="Geprüft.",
                evidence=[],
                mode="copilot",
                model="human-review",
                reviewed_at="2026-11-17T10:00:00Z",
                reviewer="Prüferin",
            )
        ]
        store.save(project)
        runner = StructuredTaskRunner(project, MergingModel(project), store)
        await deduplicate_requirements(project, runner)
        assert [r.id for r in project.analysis.requirements] == ["ref-a"]
        assert any("ref-b" in w and "fachlich" in w for w in project.analysis.warnings)

    asyncio.run(scenario())
