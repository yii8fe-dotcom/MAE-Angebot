"""Whole-catalogue and whole-offer tasks use the model's input limit, not the packet cap.

Diagnose 2 (2026-11-18, v0.1.7): duplicate merging of 543 requirements failed locally
because the catalogue exceeded 200 KB, and every ~400 KB offer was cut into parts, so
one packet of ten requirements needed about fourteen model calls.
"""

import asyncio
import json

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.requirement_deduplication import deduplicate_requirements
from app.application.analysis.prompts.prompt_registry import DEDUPLICATE, STRUCTURE
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_prompts import FULL_CONTEXT_KINDS
from app.domain.evidence_models import (
    AtomicRequirementRecord,
    DocumentStructureResponse,
    RequirementDeduplicationResponse,
    SourceCitation,
)
from app.domain.processing_issues import open_issues
from app.infrastructure.budgeting import MAX_CALL_INPUT_BYTES
from tests.application.analysis.pipeline.test_catalogue_comparison import project_fixture


class DedupClient:
    def __init__(self):
        self.calls = []

    async def run_structured_task(self, kind, payload, schema, model):
        self.calls.append((kind, len(json.dumps(payload, ensure_ascii=False).encode())))
        return {"complete": True, "groups": []}


def test_a_catalogue_over_200_kb_is_deduplicated_in_one_call(tmp_path):
    project = project_fixture(1)
    project.analysis.extracted_requirements = [
        AtomicRequirementRecord(
            id=f"ref-{i:04}",
            title=f"Anforderung {i}",
            text="Die Anlage muss " + "zuverlässig " * 50 + f"Punkt {i} erfüllen.",
            evidence=[SourceCitation(document_id="ref", section_id="s0", quote="x")],
        )
        for i in range(600)
    ]
    client, store = DedupClient(), ProjectStore(tmp_path)
    runner = StructuredTaskRunner(project, client, store)
    assert asyncio.run(deduplicate_requirements(project, runner))
    [(kind, size)] = client.calls
    assert kind == "requirement_deduplication" and size > MAX_CALL_INPUT_BYTES
    assert not open_issues(project, "requirement_deduplication")
    assert len(project.analysis.requirements) == 600


def test_only_whole_context_tasks_change_their_signature(tmp_path):
    project = project_fixture(1)
    runner = StructuredTaskRunner(project, None, ProjectStore(tmp_path))
    assert runner.full_budget.input_tokens > runner.budget.input_tokens
    # Structuring and extraction keep the packet budget, so their stored stages and
    # the analysis fingerprint (which uses runner.budget) stay valid on resume.
    structuring = runner.signature("document_structuring", STRUCTURE, DocumentStructureResponse)
    assert runner.budget.settings in structuring
    dedup = runner.signature(
        "requirement_deduplication", DEDUPLICATE, RequirementDeduplicationResponse
    )
    assert runner.full_budget.settings in dedup and runner.budget.settings not in dedup
    assert {"comparison_batch", "criterion_evidence", "requirement_deduplication"} <= (
        FULL_CONTEXT_KINDS
    )


def test_an_explicitly_small_budget_is_never_widened(tmp_path):
    project = project_fixture(1)
    project.run.requested_input_tokens = project.run.job_input_tokens = 40_000
    runner = StructuredTaskRunner(project, None, ProjectStore(tmp_path))
    assert runner.full_budget.input_tokens == runner.budget.input_tokens == 40_000


def test_a_criterion_over_200_kb_is_scored_with_the_full_input(tmp_path):
    """Diagnose 5 (v0.1.10): three criteria exceeded the packet cap and stayed unscored."""
    import pytest

    from app.application.analysis.prompts.prompt_registry import SCORE_INSTRUCTION
    from app.application.analysis.tasks.task_prompts import make_prompt
    from app.application.evaluation.scoring import PointResponse, _scoring_input
    from app.infrastructure.budgeting import BudgetExceededError

    project = project_fixture(1)
    runner = StructuredTaskRunner(project, None, ProjectStore(tmp_path))
    payload = {
        "criterion": {"id": "c"},
        "suppliers": [{"supplier_id": "s", "notes": "Ö" * 150_000}],
    }
    with pytest.raises(BudgetExceededError):
        make_prompt("criterion_scoring", SCORE_INSTRUCTION, payload, PointResponse, runner.budget)
    budget = runner.budget_for("criterion_scoring")
    selected, instruction = _scoring_input(payload, budget)
    assert selected == payload and instruction == SCORE_INSTRUCTION
    prompt = make_prompt("criterion_scoring", instruction, selected, PointResponse, budget)
    assert len(prompt.encode()) > MAX_CALL_INPUT_BYTES
    assert "do not make the answer incomplete" in SCORE_INSTRUCTION
