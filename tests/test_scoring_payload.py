"""Exact reconstruction and unchanged-budget checks for scoring input sharing."""

import asyncio
import json
from copy import deepcopy

import pytest
from test_scoring import Client, Store, project_fixture

from app.budgeting import BudgetExceededError
from app.models import Evidence, Section
from app.prompt_registry import SCORE_INSTRUCTION
from app.scoring import PointResponse, _payload, _scoring_input, propose_scores
from app.scoring_payload import (
    SCORING_PAYLOAD_INSTRUCTION,
    SCORING_PAYLOAD_VERSION,
    pack_scoring_payload,
    unpack_scoring_payload,
)
from app.structured_tasks import TaskBudget, make_prompt


def serialized(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@pytest.mark.parametrize("strategy", ["calibrated-v1", "utf8-bound"])
def test_sharing_reconstructs_all_values_and_order_without_changing_input(strategy):
    statement = 'Original offer: Größenangabe 42 µm; "quoted" value.\r\nNext line.'
    table = {
        "rows": [
            {"row": 1, "column": 1, "text": statement, "span": 2},
            {"row": 2, "column": 1, "text": statement, "span": 1},
        ],
        "format": {"orientation": "landscape", "widths": [3.25, 5.0]},
    }
    payload = {
        "criterion": {"id": "service", "rubric": statement},
        "requirements": [{"id": "req-1", "text": statement, "conditions": statement}],
        "suppliers": [
            {
                "supplier_id": supplier,
                "documents": [
                    {
                        "document_id": f"offer-{supplier}",
                        "sections": [
                            {"id": f"section-{index}", "text": statement, "table": table}
                            for index in range(12)
                        ],
                    }
                ],
                "data_gaps": [statement, statement],
                "results": [{"requirement_id": "req-1", "status": "partial", "points": None}],
            }
            for supplier in ["supplier-a", "supplier-b"]
        ],
        "source_fragments": [table, table],
        "varied_values": [True, False, None, 0, 0.0, -0.0, 9.25, "", {}, []],
    }
    original = serialized(payload)

    packed = pack_scoring_payload(payload, strategy)

    assert packed["representation"] == SCORING_PAYLOAD_VERSION
    assert packed["shared_values"]
    assert serialized(payload) == original
    assert serialized(unpack_scoring_payload(packed)) == original
    assert serialized(pack_scoring_payload(payload, strategy)) == serialized(packed)
    assert len(serialized(packed).encode("utf-8")) < len(original.encode("utf-8"))
    assert packed["data"]["criterion"]["id"] == "service"
    assert [s["supplier_id"] for s in packed["data"]["suppliers"]] == ["supplier-a", "supplier-b"]


def test_original_reference_like_source_objects_are_never_interpreted_as_storage_links():
    payload = {
        "$ref": 0,
        "untrusted": [{"$ref": 123}, {"$ref_": 456}],
        "repeated": ["Exact original text with enough repetition for sharing."] * 8,
    }
    packed = pack_scoring_payload(payload)
    assert packed["reference_key"] == "$ref__"
    assert unpack_scoring_payload(packed) == payload


@pytest.mark.parametrize("bad_index", [-1, 999, True, "0"])
def test_integrity_decoder_rejects_invalid_indices(bad_index):
    packed = pack_scoring_payload({"content": ["Repeated original evidence value."] * 8})
    packed["data"] = {packed["reference_key"]: bad_index}
    with pytest.raises(ValueError, match="Invalid or cyclic"):
        unpack_scoring_payload(packed)


def test_integrity_decoder_rejects_cycles():
    packed = pack_scoring_payload({"content": ["Repeated original evidence value."] * 8})
    packed["shared_values"] = [{packed["reference_key"]: 0}]
    packed["data"] = {packed["reference_key"]: 0}
    with pytest.raises(ValueError, match="Invalid or cyclic"):
        unpack_scoring_payload(packed)


def repeated_offer_project():
    project = project_fixture()
    project.run.analysis_mode = "catalogue_batched"
    text = "Support is available Monday to Friday; excluded on public holidays. " * 6
    for document in project.documents[1:]:
        document.sections.extend(
            Section(
                id=f"table-{index}",
                label=f"Service table {index}",
                text=text,
                kind="table",
                source_part="word/document.xml",
                source_path=f"/body/tbl[{index}]",
                blocks=[{"row": 1, "column": 1, "text": text, "span": 1}],
            )
            for index in range(40)
        )
    # Every fifth table is cited; with two neighbours each, the excerpt still spans all
    # 41 sections, so the scoring input remains large.
    for result in project.results:
        offer = next(d for d in project.documents if d.id == f"offer-{result.supplier_id}")
        result.evidence.extend(
            Evidence(document_id=offer.id, section_id=f"table-{index}", quote=text[:60])
            for index in range(2, 40, 5)
        )
    return project


def test_original_offers_with_repeated_tables_fit_without_changing_budget_or_losing_content():
    project = repeated_offer_project()
    payload = _payload(project, project.matrix.criteria[0])
    original = deepcopy(payload)
    budget = TaskBudget(
        context_tokens=40000,
        input_tokens=16000,
        output_tokens=8192,
        strategy="calibrated-v1",
    )
    before_budget = deepcopy(budget)
    with pytest.raises(BudgetExceededError):
        make_prompt("criterion_scoring", SCORE_INSTRUCTION, payload, PointResponse, budget)

    packed = pack_scoring_payload(payload, budget.strategy)
    prompt = make_prompt(
        "criterion_scoring",
        SCORE_INSTRUCTION + "\n" + SCORING_PAYLOAD_INSTRUCTION,
        packed,
        PointResponse,
        budget,
    )

    assert budget.check_input(prompt) <= budget.input_tokens
    assert budget == before_budget
    assert payload == original
    assert unpack_scoring_payload(packed) == original
    assert [len(s["documents"][0]["sections"]) for s in original["suppliers"]] == [41, 41]
    assert all("evidence" not in requirement for requirement in original["requirements"])
    assert all(source["kind"] == "offer" for source in original["source_fragments"])


def test_ordinary_payload_and_prompt_remain_identical_for_existing_job_cache(monkeypatch):
    project = project_fixture()
    payload = _payload(project, project.matrix.criteria[0])
    budget = TaskBudget.from_run(project.run)
    old_prompt = make_prompt("criterion_scoring", SCORE_INSTRUCTION, payload, PointResponse, budget)

    def unexpected_compaction(*_args):
        raise AssertionError("An already fitting input must retain its original job identity.")

    monkeypatch.setattr("app.scoring.pack_scoring_payload", unexpected_compaction)
    selected, instruction = _scoring_input(payload, budget)

    assert selected is payload and instruction == SCORE_INSTRUCTION
    assert (
        make_prompt("criterion_scoring", instruction, selected, PointResponse, budget) == old_prompt
    )


def test_scoring_uses_lossless_fallback_and_validates_scores_against_original_ids():
    project, client, store = repeated_offer_project(), Client(), Store()
    project.run.context_tokens = 40000
    project.run.job_input_tokens = 16000
    project.run.output_tokens = 8192
    payload = _payload(project, project.matrix.criteria[0])
    budget = TaskBudget.from_run(project.run)
    with pytest.raises(BudgetExceededError):
        make_prompt("criterion_scoring", SCORE_INSTRUCTION, payload, PointResponse, budget)
    original_documents = [d.model_dump() for d in project.documents]

    assert asyncio.run(propose_scores(project, client, store))

    assert len(client.calls) == 1
    assert client.calls[0][1]["representation"] == SCORING_PAYLOAD_VERSION
    assert unpack_scoring_payload(client.calls[0][1]) == payload
    assert [(s.supplier_id, s.points) for s in project.matrix.scores] == [("a", 10), ("b", 7)]
    assert [d.model_dump() for d in project.documents] == original_documents
    assert TaskBudget.from_run(project.run) == budget
    project.matrix.scores = []
    assert asyncio.run(propose_scores(project, client, store))
    assert len(client.calls) == 1
    assert [(s.supplier_id, s.points) for s in project.matrix.scores] == [("a", 10), ("b", 7)]
