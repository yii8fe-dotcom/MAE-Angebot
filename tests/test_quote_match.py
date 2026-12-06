"""Tolerant quote check (v0.1.11).

Diagnose 3 (2026-11-18, v0.1.10): the same extraction packets failed their quote
correction in every run, and whole-offer comparisons were rejected for quotes and for
JSON with an extra field. Quotes that identify the original passage are now accepted
and replaced by that passage; changed numbers and negations are still rejected.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.application.analysis.pipeline.catalogue_comparison import validate_rows
from app.application.analysis.pipeline.source_extraction import correct_citations, source_evidence
from app.application.analysis.retrieval import validate_citations
from app.domain.evidence_models import (
    AtomicRequirementRecord,
    CitationRepairPlan,
    ReferenceResponse,
    SourceCitation,
    SourceFragment,
)
from app.infrastructure.quote_match import anchor, locate
from app.infrastructure.response_validation import json_content, response_shape

TEXT = (
    "Die Anlage muss mit „Druckluft“ (6 bar) betrieben werden – ohne Öl.\n"
    "Die Nennspannung beträgt 400 V.\n"
    "| Gewicht | 12,5 kg |\n"
    "Die Wartung erfolgt jährlich durch den Hersteller.\n"
    "Ersatzteile sind nicht im Lieferumfang enthalten."
)


def fragment(section_id="s", text=TEXT, document_id="d"):
    return SourceFragment(
        id=f"f-{section_id}",
        document_id=document_id,
        section_id=section_id,
        label=section_id,
        kind="offer",
        text=text,
        start=0,
        end=len(text),
    )


@pytest.mark.parametrize(
    "quote, original",
    [
        (
            'die Anlage muss mit "Druckluft" (6 bar) betrieben werden - ohne Öl.',
            "Die Anlage muss mit „Druckluft“ (6 bar) betrieben werden – ohne Öl.",
        ),
        ("Nennspannung beträgt 400V", "Nennspannung beträgt 400 V"),
        ("Gewicht 12,5 kg", "Gewicht | 12,5 kg"),
        ("Die War­tung erfolgt", "Die Wartung erfolgt"),
    ],
)
def test_typographic_differences_resolve_to_the_original_passage(quote, original):
    assert locate(quote, [TEXT]) == (original, "typography")


def test_an_ellipsis_spans_the_original_text_between_its_pieces():
    found, level = locate("Die Anlage muss mit … betrieben werden", [TEXT])
    assert level == "gaps"
    assert found == "Die Anlage muss mit „Druckluft“ (6 bar) betrieben werden"


def test_a_paraphrase_is_anchored_to_the_shortest_covering_passage():
    assert (
        anchor("Wartung jährlich durch Hersteller erfolgt", [TEXT])
        == "Die Wartung erfolgt jährlich durch den Hersteller."
    )


@pytest.mark.parametrize(
    "quote",
    [
        "Die Nennspannung beträgt 230 V.",  # changed number
        "Die Wartung erfolgt nicht jährlich durch den Hersteller.",  # added negation
        "Ersatzteile sind im Lieferumfang enthalten.",  # passage negates the claim
        "Die Anlage arbeitet vollautomatisch mit Hydraulik.",  # unrelated
    ],
)
def test_changed_numbers_negations_and_unrelated_text_are_never_accepted(quote):
    assert locate(quote, [TEXT]) is None
    assert anchor(quote, [TEXT]) is None


def test_citations_carry_the_original_passage_and_the_right_section():
    citations = [
        SourceCitation(document_id="d", section_id="s", quote="Nennspannung beträgt 400V"),
        SourceCitation(document_id="d", section_id="other", quote="Gewicht 12,5 kg"),
    ]
    validate_citations(citations, [fragment("s"), fragment("other", "Kein Bezug.")])
    assert [(c.section_id, c.quote) for c in citations] == [
        ("s", "Nennspannung beträgt 400 V"),
        ("s", "Gewicht | 12,5 kg"),
    ]
    with pytest.raises(ValueError):
        validate_citations(
            [SourceCitation(document_id="d", section_id="s", quote="Gewicht 99 kg")],
            [fragment("s")],
        )


def test_a_context_only_draft_is_kept_when_its_correction_finds_no_primary_quote():
    primary, context = fragment("p", "Andere Stelle."), fragment("c")
    citation = SourceCitation(document_id="d", section_id="c", quote="400 V")
    # The primary-source rule still asks for a correction first.
    assert source_evidence([citation], [primary, context], [primary])[1]
    draft = AtomicRequirementRecord(
        title="Spannung", text="Nennspannung 400 V", evidence=[citation]
    ).model_dump()
    plan = CitationRepairPlan(drafts={0: draft}, reasons={0: ["primary required"]})
    calls = []

    async def correct_rows(*args, **_kwargs):
        calls.append(args)
        return [], ValueError("Zeilen blieben ungültig.")

    runner = SimpleNamespace(
        project=SimpleNamespace(
            analysis=SimpleNamespace(jobs={"job": SimpleNamespace(citation_repair=plan)})
        ),
        correct_rows=correct_rows,
    )
    bundle = SimpleNamespace(
        sources=[primary, context], primary=[primary], payload=lambda: {"source_fragments": []}
    )
    result = ReferenceResponse(complete=True, requirements=[])
    assert asyncio.run(correct_citations(runner, bundle, result, "job")) is None
    assert len(calls) == 1
    assert [r.title for r in result.requirements] == ["Spannung"]


def test_json_with_surrounding_prose_or_an_extra_field_is_read():
    row = {
        "requirement_id": "r1",
        "complete": True,
        "status": "not_evidenced",
        "rationale": "Keine Aussage im Angebot.",
        "evidence": [],
    }
    answer = "Hier das Ergebnis:\n" + json.dumps({"complete": True, "results": [row]})
    assert json.loads(json_content(answer))["results"] == [row]
    job = SimpleNamespace(
        response_text=answer,
        context_lost=False,
        response_failure_reason=None,
        validation_feedback=[],
    )
    accepted, rejected = validate_rows(job, {"r1"}, [fragment()])
    assert set(accepted) == {"r1"} and not rejected


def test_two_json_objects_stay_ambiguous_and_broken_json_never_yields_an_inner_object():
    assert json_content('{"a": 1}\n{"a": 2}') == '{"a": 1}\n{"a": 2}'
    broken = 'Antwort: {"results": [{"requirement_id": "r1"}'
    assert json_content(broken) == broken


def test_the_answer_shape_reports_structure_but_no_content():
    shape = response_shape('Vorab "geheim" {"results": [1], "complete": tru')
    assert shape["response_start"] == "text" and shape["json_error"]
    assert "geheim" not in json.dumps(shape)
    assert response_shape('{"results": [], "complete": true}')["top_level_keys"] == (
        "complete:results"
    )
