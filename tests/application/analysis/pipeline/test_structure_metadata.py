"""Offline checks of the actual Word inventory and the serialized model requests."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.document_structure import (
    source_units,
    structure_and_record,
    structure_document,
    structure_payload,
)
from app.application.analysis.pipeline.offer_parts import OfferBlocks, offer_projection
from app.application.analysis.prompts.prompt_registry import SYSTEM
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import OfferPartPlan
from app.domain.processing_issues import open_issues
from app.infrastructure.budgeting import MAX_CALL_INPUT_BYTES
from tests.application.analysis.pipeline.test_catalogue_comparison import project_fixture
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel
from tests.application.analysis.pipeline.test_semantic_documents import W, p, word


def runner_for(document, model=None):
    project = project_fixture(1)
    project.documents = [document]
    return StructuredTaskRunner(project, model or FakeModel(), SimpleNamespace(save=lambda _: None))


def styled_document(body, styles, numbering=""):
    parts = {"word/styles.xml": f'<w:styles xmlns:w="{W}">{styles}</w:styles>'}
    if numbering:
        parts["word/numbering.xml"] = f'<w:numbering xmlns:w="{W}">{numbering}</w:numbering>'
    return read_document("Formate.docx", word(body, parts), "offer")


def test_many_word_formats_are_complete_and_local_to_each_window_and_seam():
    body, styles, numbering = [], [], []
    for i in range(800):
        body.append(p(str(i), f'<w:pPr><w:pStyle w:val="S{i}"/></w:pPr>'))
        styles.append(
            f'<w:style w:styleId="S{i}"><w:basedOn w:val="Base"/>'
            f'<w:pPr><w:numPr><w:numId w:val="{i + 1}"/></w:numPr></w:pPr></w:style>'
        )
        numbering.append(
            f'<w:num w:numId="{i + 1}"><w:abstractNumId w:val="{i}"/></w:num>'
            f'<w:abstractNum w:abstractNumId="{i}"><w:lvl w:ilvl="0">'
            '<w:lvlText w:val="%1."/><w:rPr><w:rStyle w:val="Marker"/></w:rPr>'
            "</w:lvl></w:abstractNum>"
        )
    styles.extend(
        [
            '<w:style w:styleId="Base"><w:pPr><w:keepNext/></w:pPr></w:style>',
            '<w:style w:styleId="Marker"/>',
        ]
    )
    doc = styled_document("".join(body), "".join(styles), "".join(numbering))
    runner = runner_for(doc)
    plan = asyncio.run(structure_and_record(runner.project, runner, doc))
    assert plan and not open_issues(runner.project)
    jobs = [runner.project.analysis.jobs[j] for j in plan.jobs]
    assert set(plan.jobs) == set(runner.project.analysis.jobs)
    assert {j.kind for j in jobs} == {"document_structuring", "document_structure_boundary"}
    windows = sum(j.kind == "document_structuring" for j in jobs)
    assert len(jobs) - windows == windows - 1
    seen = []
    for job in jobs:
        assert job.status == "completed"
        assert job.input_utf8_bytes == len((SYSTEM + job.prompt).encode()) <= MAX_CALL_INPUT_BYTES
        packet = json.loads(job.prompt)["source_data"]
        formats = packet["format_definitions"]
        indices = [int(e["text"]) for e in packet["elements"]]
        assert set(formats["styles"]) == {"Marker", *(f"S{i}" for i in indices)}
        assert set(formats["numbering"]) == {str(i + 1) for i in indices}
        assert all(
            definition == doc.structure_metadata[catalog][key]
            for catalog, entries in formats.items()
            for key, definition in entries.items()
        )
        for i in indices:
            chain = formats["styles"][f"S{i}"]
            assert [s["attributes"]["styleId"] for s in chain] == [f"S{i}", "Base"]
            num = formats["numbering"][str(i + 1)]
            assert num["numbering"]["attributes"]["numId"] == str(i + 1)
            assert num["abstract"]["attributes"]["abstractNumId"] == str(i)
        if job.kind == "document_structuring":
            seen.extend(indices)
    assert seen == list(range(800))


def test_partial_and_empty_runs_keep_their_own_styles_and_paragraph_dependencies():
    doc = styled_document(
        '<w:p><w:pPr><w:pStyle w:val="Para"/><w:numPr><w:numId w:val="4"/></w:numPr></w:pPr>'
        '<w:r><w:rPr><w:rStyle w:val="revision"/></w:rPr><w:t>ä𝄞</w:t></w:r>'
        '<w:r><w:rPr><w:rStyle w:val="Empty"/></w:rPr></w:r><w:r><w:t>xy</w:t></w:r>'
        '<w:r><w:rPr><w:rStyle w:val="Tail"/></w:rPr></w:r></w:p>',
        "".join(f'<w:style w:styleId="{i}"/>' for i in ["Para", "Empty", "Tail"])
        + '<w:style w:styleId="revision"><w:link w:val="Linked"/></w:style>'
        '<w:style w:styleId="Linked"><w:link w:val="revision"/></w:style>',
        '<w:num w:numId="4"><w:abstractNumId w:val="7"/></w:num>'
        '<w:abstractNum w:abstractNumId="7"><w:lvl w:ilvl="0"/></w:abstractNum>',
    )
    (section,) = doc.sections
    units = source_units(
        doc, {str(i): {"section_id": section.id, "start": i, "end": i + 1} for i in range(4)}
    )
    for (key, f), text, styles in zip(
        units.items(),
        "ä𝄞xy",
        [{"revision", "Linked"}, {"revision", "Linked"}, {"Empty"}, {"Tail"}],
        strict=True,
    ):
        packet = structure_payload(doc, {key: f})
        assert f.text == text
        assert set(packet["format_definitions"]["styles"]) == {"Para"} | styles
        assert set(packet["format_definitions"]["numbering"]) == {"4"}


def test_linearized_formula_retains_its_character_style_only_on_its_span():
    doc = styled_document(
        '<w:p><m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        '<m:r><w:rPr><w:rStyle w:val="Formula"/></w:rPr><m:t>x</m:t></m:r></m:oMath>'
        "<w:r><w:t>.</w:t></w:r></w:p>",
        '<w:style w:styleId="Formula"/>',
    )
    (section,) = doc.sections
    units = source_units(
        doc,
        {
            "math": {"section_id": section.id, "start": 0, "end": 1},
            "text": {"section_id": section.id, "start": 1, "end": 2},
        },
    )
    assert units["math"].text == "x"
    assert set(structure_payload(doc, {"math": units["math"]})["format_definitions"]["styles"]) == {
        "Formula"
    }
    assert "format_definitions" not in structure_payload(doc, {"text": units["text"]})


def test_run_format_boundaries_split_a_short_word_paragraph_losslessly():
    body = (
        "<w:p>"
        + "".join(
            f'<w:r><w:rPr><w:rStyle w:val="R{i}"/></w:rPr><w:t>{i}</w:t></w:r>' for i in range(8)
        )
        + "</w:p>"
    )
    styles = "".join(
        f'<w:style w:styleId="R{i}"><w:name w:val="{"ä" * 18_000}"/></w:style>' for i in range(8)
    )
    doc = styled_document(body, styles)
    runner = runner_for(doc)
    plan = asyncio.run(structure_document(doc, runner))
    restored = source_units(doc, plan.spans)
    assert len(restored) > 1
    assert "".join(f.text for f in restored.values()) == "01234567"
    for _, packet, _ in runner.client.calls:
        assert set(packet["format_definitions"]["styles"]) == {
            "R" + digit for e in packet["elements"] for digit in e["text"]
        }
        for e in packet["elements"]:
            (block,) = e["provenance"]["blocks"]
            assert block["style_ids"] == ["R" + digit for digit in e["text"]]
            assert [r["offset"] for r in block["formatting"]] == list(range(e["start"], e["end"]))

    projection = offer_projection([doc])
    blocks = OfferBlocks([doc], projection, [plan])
    for _, fragment in blocks.elements.values():
        section = blocks.section(fragment, include_formats=True)
        assert set(section["format_definitions"]["styles"]) == {"R" + d for d in fragment.text}
    parts = blocks.materialize(
        OfferPartPlan(complete=True, parts=[{"block_ids": [b]} for b in blocks.blocks])
    )
    for part in parts:
        (projected,) = part.documents
        assert set(projected["format_definitions"]["styles"]) == {
            "R" + digit for s in projected["sections"] for digit in s["text"]
        }


def test_indivisible_definition_records_one_specific_document_issue(tmp_path):
    doc = styled_document(
        p("A", '<w:pPr><w:pStyle w:val="Huge"/></w:pPr>'),
        f'<w:style w:styleId="Huge"><w:name w:val="{"a" * MAX_CALL_INPUT_BYTES}"/></w:style>',
    )
    project, model, store = project_fixture(1), FakeModel(), ProjectStore(tmp_path)
    project.documents = [doc]
    for _ in range(2):
        runner = StructuredTaskRunner(project, model, store)
        assert asyncio.run(structure_and_record(project, runner, project.documents[0])) is None
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        (issue,) = open_issues(project, "document_structuring")
        assert issue.document_id == doc.id and not issue.retryable
        assert "Strukturmetadaten" in issue.reason and "Eingabebudget" in issue.reason
        assert issue.validation_feedback[0]["field"] == ["elements", doc.sections[0].id]
    assert not model.calls
    assert doc.id not in project.analysis.document_plans


@pytest.mark.parametrize("terminal_success", [True, False])
def test_incomplete_seam_narrows_before_correction_and_retains_terminal_policy(terminal_success):
    doc = styled_document("".join(p(str(i)) for i in range(4)), "")

    class Model(FakeModel):
        async def run_structured_task(self, kind, payload, *args):
            answer = await super().run_structured_task(kind, payload, *args)
            if kind == "document_structuring":
                answer["complete"] = len(payload["elements"]) <= 2
            else:
                answer["complete"] = "_validation_retry" in payload and terminal_success
            return answer

    runner = runner_for(doc, Model())
    rejections = []
    plan = asyncio.run(structure_document(doc, runner, rejections))
    seams = [p for k, p, _ in runner.client.calls if k == "document_structure_boundary"]
    assert [([e["text"] for e in p["elements"]], "_validation_retry" in p) for p in seams] == [
        (["0", "1", "2", "3"], False),
        (["1", "2", "3"], False),
        (["1", "2"], False),
        (["1", "2"], True),
    ]
    assert len(rejections) == (0 if terminal_success else 1)
    assert {i for g in plan.groups for i in g.primary_ids} == {s.id for s in doc.sections}
