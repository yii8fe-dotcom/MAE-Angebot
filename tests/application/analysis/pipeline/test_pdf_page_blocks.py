"""A PDF page is structured by its paragraphs; citations keep pointing to the page."""

import asyncio
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.document_structure import (
    initial_units,
    plan_ignores_page_blocks,
    source_units,
)
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.tasks.task_failures import ProviderTaskError
from app.application.workflow.engine import settings_change
from app.domain.model_policy import resolve_budgets
from app.domain.models import Document, Project, Requirement, Run, Section, StartRequest, Supplier

PAGE = (
    "# 3 Technik\n\nDie Anlage muss leise sein.\n\n"
    "| Merkmal | Wert |\n| --- | --- |\n| Taktzeit | 28 s |\n\nEin Schutzzaun ist vorzusehen."
)
NEXT = "Der Betriebsdruck beträgt 6 bar."


def pdf(identifier, kind, *pages):
    return Document(
        id=identifier,
        name=identifier + ".pdf",
        kind=kind,
        sha256=identifier,
        size=1,
        page_count=len(pages),
        reader="copilot_vision",
        reader_model="m",
        sections=[
            Section(id=f"p{n}", label=f"Seite {n}", text=text, page_number=n)
            for n, text in enumerate(pages, 1)
        ],
    )


def project_fixture():
    criterion = Requirement(id="c", title="Lärm", text="Lärm", source="Test")
    return Project(
        name="PDF",
        is_demo=False,
        documents=[pdf("lh", "reference", PAGE, NEXT), pdf("an", "offer", "Die Anlage ist leise.")],
        requirements=[criterion],
        catalog_requirements=[criterion],
        suppliers=[Supplier(id="a", name="Anbieter", document_id="an")],
        run=Run(
            status="running",
            model="m",
            **resolve_budgets({"context_tokens": 328000, "max_output_tokens": 128000}),
        ),
    )


class OneTopicPerElement:
    """Structures every element by itself and extracts each element as one requirement."""

    def __init__(self):
        self.calls = []

    async def run_structured_task(self, kind, payload, *_):
        self.calls.append((kind, payload))
        if kind.startswith("document_structur"):
            groups = [
                {"topic": f"Thema {i}", "role": "content", "primary_ids": [i]}
                for i in payload["primary_ids"]
            ]
            return {"complete": True, "groups": groups}
        if kind == "reference":
            [source] = payload["source_fragments"]
            evidence = {k: source[k] for k in ("document_id", "section_id")}
            text = source["text"].strip()
            row = {"title": text, "text": text, "evidence": [{**evidence, "quote": text}]}
            return {"complete": True, "requirements": [row], "context_scope": "local"}
        raise RuntimeError("the test ends after the extraction")


def test_page_blocks_become_elements_and_citations_keep_their_page(tmp_path):
    project, model, store = project_fixture(), OneTopicPerElement(), ProjectStore(tmp_path)

    async def scenario():
        with pytest.raises(ProviderTaskError):
            await run_evidence_pipeline(project, model, store)

    asyncio.run(scenario())
    structured = next(p for k, p in model.calls if k == "document_structuring")
    assert [e["text"].strip() for e in structured["elements"]] == [
        "# 3 Technik\n\nDie Anlage muss leise sein.",
        "| Merkmal | Wert |\n| --- | --- |\n| Taktzeit | 28 s |",
        "Ein Schutzzaun ist vorzusehen.",
        NEXT,
    ]
    assert all(e["provenance"]["page_number"] for e in structured["elements"])
    requirements = project.analysis.extracted_requirements
    assert [r.evidence[0].section_id for r in requirements] == ["p1", "p1", "p1", "p2"]

    plan = project.analysis.document_plans["lh"]
    units = source_units(project.documents[0], plan.spans)
    assert "".join(f.text for f in units.values()) == PAGE + NEXT
    restored = ProjectStore(tmp_path).get(project.id)
    again = source_units(restored.documents[0], restored.analysis.document_plans["lh"].spans)
    assert [f.id for f in again.values()] == [f.id for f in units.values()]


def test_only_the_table_itself_carries_its_column_names():
    units = list(initial_units(project_fixture().documents[0]).values())
    assert ["table_context" in f.provenance for f in units] == [False, True, False, False]


def test_other_readers_keep_their_own_elements():
    document = project_fixture().documents[0]
    for reader in ("text", "pdf_extractor"):
        document.reader = reader
        assert list(initial_units(document)) == ["p1", "p2"]


def test_an_earlier_whole_page_plan_is_replaced_at_the_next_start():
    project = project_fixture()
    document = project.documents[0]
    whole = {f"p{n}": {"section_id": f"p{n}", "start": 0, "end": 1} for n in (1, 2)}
    old = SimpleNamespace(spans=whole)
    new = SimpleNamespace(
        spans={
            i: {"section_id": f.section_id, "start": f.start, "end": f.end}
            for i, f in initial_units(document).items()
        }
    )
    assert plan_ignores_page_blocks(document, old)
    assert not plan_ignores_page_blocks(document, new)
    document.sections = []  # Pages are read again; the plan is replaced for that reason.
    assert not plan_ignores_page_blocks(document, old)

    from app.application.analysis.pipeline.evidence_pipeline import EVIDENCE_VERSION

    project = project_fixture()
    project.analysis.version, project.analysis.fingerprint = EVIDENCE_VERSION, "done"
    request = StartRequest(
        mode="copilot", model="m", consent=True, analysis_mode=project.run.analysis_mode
    )
    for plan, changed in ((old, True), (new, False)):
        project.analysis.document_plans = {"lh": plan}
        assert settings_change(project, request).pipeline_changed is changed


def test_endpoint_lists_places_without_a_requirement(client):
    project = project_fixture()
    from app.domain.evidence_models import AtomicRequirementRecord

    evidence = [{"document_id": "lh", "section_id": "p1", "quote": "Die Anlage muss leise sein."}]
    project.analysis.extracted_requirements = [
        AtomicRequirementRecord(id="r", title="Lärm", text="Leise", evidence=evidence)
    ]
    client.app.state.store.save(project)
    answer = client.get(f"/api/projects/{project.id}/uncovered-statements").json()
    assert answer["available"] and answer["checked"] == 4
    assert [(p["section_id"], p["text"]) for p in answer["places"]] == [
        ("p1", "Taktzeit | 28 s"),
        ("p1", "Ein Schutzzaun ist vorzusehen."),
        ("p2", NEXT),
    ]
    assert client.get("/api/projects/unknown/uncovered-statements").status_code == 404
