"""Whole-catalogue and whole-offer tasks use the model's input limit, not the packet cap.

Diagnose 2 (2026-11-18, v0.1.7): duplicate merging of 543 requirements failed locally
because the catalogue exceeded 200 KB, and every ~400 KB offer was cut into parts, so
one packet of ten requirements needed about fourteen model calls.
"""

import asyncio
import json

from test_catalogue_comparison import project_fixture

from app.budgeting import MAX_CALL_INPUT_BYTES
from app.evidence_models import (
    AtomicRequirementRecord,
    DocumentStructureResponse,
    RequirementDeduplicationResponse,
    SourceCitation,
)
from app.processing_issues import open_issues
from app.prompt_registry import DEDUPLICATE, STRUCTURE
from app.requirement_deduplication import deduplicate_requirements
from app.store import ProjectStore
from app.structured_tasks import FULL_CONTEXT_KINDS, StructuredTaskRunner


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
