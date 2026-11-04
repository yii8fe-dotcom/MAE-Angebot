"""Offline integration: model-selected grouping survives storage and comparison."""

import asyncio
import json

from test_evidence_pipeline import fixture_project

from app.evidence_pipeline import run_evidence_pipeline
from app.models import Section
from app.prompt_registry import EXTRACT, SYSTEM_POLICY_VERSION, prompt_version
from app.store import ProjectStore


def test_grouped_requirement_reaches_comparison_intact_and_resumes(tmp_path):
    async def scenario():
        project = fixture_project(matrix=True)
        project.run.requested_output_tokens = None
        project.run.context_tokens = 200_000
        project.run.job_input_tokens = 120_000
        project.run.output_tokens = 32_000
        project.matrix.mandatory = []
        reference, offer = project.documents
        reference.sections = [
            Section(
                id="r1", label="Schnittstelle", text="Lokale OPC-UA-Schnittstelle erforderlich."
            ),
            Section(
                id="r2",
                label="Daten",
                text=(
                    "Bereitzustellen sind: Betriebszustand, Gutmenge, Ausschussmenge, "
                    "aktive Störung und Format."
                ),
            ),
            Section(id="r3", label="Betrieb", text="Ohne Cloudpflicht."),
        ]
        offer.sections = [
            Section(
                id="a1",
                label="Datenaustausch",
                text=(
                    "Lokale OPC-UA-Schnittstelle ohne Cloud: Betriebszustand, Gutmenge, "
                    "aktive Störung und Format. Zur Ausschussmenge erfolgt keine Angabe."
                ),
            )
        ]
        originals = [d.model_dump() for d in project.documents]
        text = (
            "Eine lokale OPC-UA-Schnittstelle muss Betriebszustand, Gutmenge, "
            "Ausschussmenge, aktive Störung und Format bereitstellen."
        )
        conditions = "Keine Cloudpflicht."
        calls = []

        def citations(fragments):
            return [
                {"document_id": f["document_id"], "section_id": f["section_id"], "quote": f["text"]}
                for f in fragments
            ]

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                calls.append((kind, payload))
                fragments = payload.get("source_fragments", [])
                if kind == "document_structuring":
                    return {
                        "complete": True,
                        "groups": [
                            {
                                "topic": "Datenaustausch",
                                "role": "content",
                                "primary_ids": payload["primary_ids"],
                            }
                        ],
                    }
                if kind == "reference":
                    assert len(fragments) == 3
                    return {
                        "complete": True,
                        "requirements": [
                            {
                                "title": "Lokale OPC-UA-Schnittstelle",
                                "text": text,
                                "conditions": conditions,
                                "priority": "Muss",
                                "evidence": citations(fragments),
                            }
                        ],
                    }
                if kind == "mapping":
                    return {
                        "complete": True,
                        "matches": [{"criterion_id": "c-takt", "rationale": "Offline-Zuordnung"}],
                    }
                if kind == "claim_extraction":
                    return {
                        "complete": True,
                        "claims": [
                            {"text": fragments[0]["text"], "evidence": citations(fragments)}
                        ],
                    }
                if kind == "claim_routing":
                    return {
                        "complete": True,
                        "routes": [
                            {
                                "claim_id": claim["id"],
                                "requirement_ids": [r["id"] for r in payload["requirements"]],
                                "rationale": "Schnittstelle",
                            }
                            for claim in payload["claims"]
                        ],
                    }
                if kind == "reference_context":
                    return {"complete": True, "evidence": citations(fragments)}
                assert kind == "comparison"
                requirement = payload["requirement"]
                assert requirement["text"] == text
                assert requirement["conditions"] == conditions
                assert len(requirement["condition_specs"]) == 1
                assert requirement["condition_specs"][0]["text"] == text
                assert {f["section_id"] for f in fragments if f["kind"] == "reference"} == {
                    "r1",
                    "r2",
                    "r3",
                }
                return {
                    "complete": True,
                    "requirement_id": requirement["id"],
                    "condition_results": [
                        {
                            "complete": True,
                            "condition_id": requirement["condition_specs"][0]["id"],
                            "status": "partial",
                            "rationale": "Vier Datenpunkte belegt; Ausschussmenge nicht nachgewiesen.",
                            "evidence": citations([f for f in fragments if f["kind"] == "offer"]),
                            "clarification": "Wird auch die Ausschussmenge bereitgestellt?",
                        }
                    ],
                }

        store = ProjectStore(tmp_path)
        model = Model()
        assert await run_evidence_pipeline(project, model, store)
        assert len(project.analysis.requirements) == len(project.requirements) == 1
        requirement = project.requirements[0]
        assert requirement.text == text and requirement.conditions == conditions
        assert {e.section_id for e in requirement.evidence} == {"r1", "r2", "r3"}
        assert len(project.results) == 1 and project.results[0].status == "partial"
        assert "Ausschussmenge" in project.results[0].clarification
        assert [kind for kind, _ in calls].count("comparison") == 1
        job = next(j for j in project.analysis.jobs.values() if j.kind == "reference")
        body = json.loads(job.prompt)
        assert body["instruction"] == EXTRACT
        assert body["system_policy_version"] == SYSTEM_POLICY_VERSION
        assert job.task_version == prompt_version("reference")
        assert [d.model_dump() for d in project.documents] == originals

        resumed_store = ProjectStore(tmp_path)
        restored = resumed_store.get(project.id)
        count = len(calls)
        assert await run_evidence_pipeline(restored, model, resumed_store)
        assert len(calls) == count
        assert restored.requirements[0].model_dump() == requirement.model_dump()
        assert restored.results[0].model_dump() == project.results[0].model_dump()

    asyncio.run(scenario())
