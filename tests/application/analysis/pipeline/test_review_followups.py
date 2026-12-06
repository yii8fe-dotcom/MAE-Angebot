"""Regressions found by the independent cross-check of the app-wide fix set."""

import asyncio

from app.adapters.outbound.documents.documents import read_catalog, read_document
from app.adapters.outbound.documents.extractor_adapter import block_text
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.catalogue_comparison import current_human_review
from app.application.analysis.pipeline.document_structure import UNCHECKED_SEAM, structure_documents
from app.application.analysis.retrieval import review_source_fingerprint
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.ingestion.preprocessing import prepare_documents
from app.application.workflow.demo import create_demo
from app.domain.models import Evidence, Result, Section
from app.domain.processing_issues import open_issues
from tests.adapters.outbound.documents.test_extractor import canonical
from tests.adapters.outbound.documents.test_io_regressions import (
    catalog_xlsx,
    project_with,
    stored_extractor,
)
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project


def test_failed_extractor_page_is_extracted_again_on_resume(scan_pdf, tmp_path, monkeypatch):
    document = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)

    def payload_for(doc, run):
        payload = canonical(doc)
        if run == 1:
            payload["pages"][1].update(state="FAILED", extraction_completed=False, blocks=[])
        return payload

    calls = stored_extractor(monkeypatch, payload_for)
    project, store = project_with(document), ProjectStore(tmp_path)
    asyncio.run(prepare_documents(project, object(), store))
    assert not document.read_complete
    asyncio.run(prepare_documents(project, object(), store))
    assert len(calls) == 2 and document.read_complete


def test_extractor_text_keeps_children_below_a_caption_and_sparse_table_columns():
    nested = {"caption": "Antriebsdaten", "children": [{"text": "Maximale Drehzahl 120 1/min."}]}
    assert block_text(nested).splitlines() == ["Antriebsdaten", "Maximale Drehzahl 120 1/min."]
    table = {
        "cells": [
            {"row": 0, "col": 0, "text": "Parameter"},
            {"row": 0, "col": 1, "text": "Minimum"},
            {"row": 0, "col": 2, "text": "Maximum"},
            {"row": 1, "col": 0, "text": "Drehzahl"},
            {"row": 1, "col": 2, "text": "120"},
        ]
    }
    assert block_text(table).splitlines()[-1] == "| Drehzahl |  | 120 |"


def test_merged_id_cells_are_not_copied_into_duplicate_ids():
    def build(sheet):
        sheet.append(["ID", "Anforderung", "Priorität"])
        sheet.append(["R-1", "Not-Halt an jeder Station", "Muss"])
        sheet.append([None, "Schutzzaun 2 m hoch", None])
        sheet.merge_cells("A2:A3")
        sheet.merge_cells("C2:C3")

    _, requirements = read_catalog("Katalog.xlsx", catalog_xlsx(build))
    assert [(r.id, r.priority) for r in requirements] == [("R-1", "Muss"), ("REQ-002", "Muss")]


def test_review_with_quotes_missing_from_current_sections_is_not_current():
    project = create_demo()
    supplier = project.suppliers[0]
    requirement = project.requirements[0]
    offer = next(d for d in project.documents if d.id == supplier.document_id)
    section = offer.sections[0]
    result = Result(
        requirement_id=requirement.id,
        supplier_id=supplier.id,
        status="fulfilled",
        rationale="Geprüft.",
        evidence=[Evidence(document_id=offer.id, section_id=section.id, quote=section.text[:20])],
        mode="copilot",
        model="human-review",
        reviewer="Prüferin",
        reviewed_at="2026-11-17T12:00:00+00:00",
        review_source_fingerprint=review_source_fingerprint(project, requirement.id, supplier.id),
    )
    assert current_human_review(project, result)
    # A re-import changes section IDs without a new file version or revision.
    offer.sections[0] = section.model_copy(update={"id": section.id + "-v3"})
    assert not current_human_review(project, result)


class SeamRejectingModel(FakeModel):
    async def run_structured_task(self, kind, payload, schema, model):
        if kind == "document_structure_boundary":
            self.calls.append((kind, payload, model))
            return {
                "complete": False,
                "groups": [{"topic": "T", "role": "content", "primary_ids": ["e1"]}],
            }
        return await super().run_structured_task(kind, payload, schema, model)


def test_rejected_seam_stays_open_for_a_retry(tmp_path):
    project, store = fixture_project(), ProjectStore(tmp_path)
    reference = project.documents[0]
    reference.sections = [
        Section(id=f"s{i}", label=f"S{i}", text=f"Absatz {i} " * 60) for i in range(30)
    ]
    project.run.job_input_tokens = 12_000
    store.save(project)
    runner = StructuredTaskRunner(project, SeamRejectingModel(project), store)
    asyncio.run(structure_documents(project, runner, [reference]))
    plan = project.analysis.document_plans[reference.id]
    assert UNCHECKED_SEAM in plan.uncertainties
    assert open_issues(project, "document_structuring")
    assert any(j.response_retry_on_resume for j in project.analysis.jobs.values())
