import asyncio

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.comparison_pass import collect_reference_context
from app.application.analysis.pipeline.pipeline_common import validate_packet
from app.application.analysis.pipeline.reference_pass import map_to_criteria, reference_pass
from app.application.analysis.retrieval import document_fragments
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import (
    DocumentGroup,
    DocumentStructurePlan,
    MappingRecord,
    PacketAssessment,
    SourceCitation,
)
from app.domain.models import Section
from app.infrastructure.fingerprint import fingerprint
from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project


def test_context_only_reference_is_covered_without_becoming_supplier_obligation(tmp_path):
    class Model:
        async def run_structured_task(self, kind, payload, *_):
            if kind == "mapping":
                return {
                    "complete": True,
                    "rows": [
                        {"id": r["id"], "matches": [], "unmapped_reason": "No fitting criterion."}
                        for r in payload["requirements"]
                    ],
                }
            assert kind == "reference"
            source = payload["source_fragments"][0]
            return {
                "complete": True,
                "context_scope": "global",
                "requirements": []
                if source["section_id"] == "context"
                else [
                    {
                        "title": "Global operating condition",
                        "text": source["text"],
                        "priority": "Muss",
                        "evidence": [
                            {
                                "document_id": source["document_id"],
                                "section_id": source["section_id"],
                                "quote": source["text"],
                            }
                        ],
                    }
                ],
            }

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.analysis.execution_mode = "targeted"
        project.documents[0].sections = [
            Section(
                id="context",
                label="Context",
                text="This is a software test. Variant references keep their original scope.",
            ),
            Section(
                id="operating",
                label="Operating condition",
                text="Every supplied subsystem must operate at ambient temperatures up to 50 C.",
            ),
        ]
        reference = project.documents[0]
        project.analysis.document_plans[reference.id] = DocumentStructurePlan(
            document_id=reference.id,
            fingerprint="model-selected-global-context",
            element_fingerprint=fingerprint([s.model_dump() for s in reference.sections]),
            groups=[
                DocumentGroup(
                    topic="Global operating conditions",
                    role="global_context",
                    primary_ids=["context", "operating"],
                )
            ],
            global_context_ids=["context", "operating"],
        )
        fragments = document_fragments(project.documents[0], 4096)
        runner = StructuredTaskRunner(project, Model(), store)
        await reference_pass(project, runner, fragments)
        assert len(project.analysis.requirements) == 1
        requirement = project.analysis.requirements[0]
        assert requirement.text == project.documents[0].sections[1].text
        assert set(project.analysis.global_reference_fragment_ids) == {f.id for f in fragments}
        assert {c.section_id for c in project.analysis.coverage.values() if c.complete} == {
            "context",
            "operating",
        }
        selected = await collect_reference_context(requirement, project, runner, fragments)
        assert selected == fragments
        project.analysis.mappings = [
            MappingRecord(
                requirement_id="removed-context-obligation",
                criterion_id=None,
                rationale="Historical mapping retained in its original job.",
                job_id="historical-mapping-job",
                candidate_fingerprint="historical-candidates",
            )
        ]
        await map_to_criteria(project, runner)
        assert {m.requirement_id for m in project.analysis.mappings} == {requirement.id}

    asyncio.run(scenario())


def test_reference_cannot_supply_fulfillment_evidence_even_when_quote_matches():
    project = fixture_project()
    reference = document_fragments(project.documents[0], 4096)[0]
    offer = document_fragments(project.documents[1], 4096)[0]
    response = PacketAssessment(
        complete=True,
        status="fulfilled",
        rationale="The requested statement appears verbatim in the supplied source.",
        evidence=[
            SourceCitation(
                document_id=reference.document_id,
                section_id=reference.section_id,
                quote=reference.text,
            )
        ],
    )
    with pytest.raises(ValueError, match="Angebotsbeleg"):
        validate_packet(response, [reference, offer])
