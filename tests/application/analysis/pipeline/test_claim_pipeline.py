import asyncio

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.claim_pipeline import (
    extract_claims,
    route_claims,
    validate_routes,
)
from app.application.analysis.retrieval import document_fragments
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import ClaimRoutingResponse, OfferClaim, SourceCitation
from app.domain.models import Requirement
from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project


def test_many_requirement_batches_never_reextract_source_and_preserve_claim_kinds(tmp_path):
    class Model:
        extractions = 0
        routes = 0

        async def run_structured_task(self, kind, payload, *_):
            if kind == "claim_extraction":
                self.extractions += 1
                assert "requirements" not in payload
                fragment = payload["source_fragments"][0]
                return {
                    "complete": True,
                    "claims": [
                        {
                            "text": fragment["text"],
                            "claim_kind": kind,
                            "scope": scope,
                            "evidence": [
                                {
                                    "document_id": fragment["document_id"],
                                    "section_id": fragment["section_id"],
                                    "quote": fragment["text"],
                                }
                            ],
                        }
                        for kind, scope in [
                            ("limitation", "global"),
                            ("option", "uncertain"),
                            ("exclusion", "local"),
                            ("deviation", "local"),
                            ("cross_reference", "local"),
                            ("assertion", "local"),
                        ]
                    ],
                }
            self.routes += 1
            # Deliberately miss global and uncertain claims. The application
            # conservatively links these while retaining explicit unrelated claims.
            return {
                "complete": True,
                "routes": [
                    {"claim_id": c["id"], "requirement_ids": [], "rationale": "No local target."}
                    for c in payload["claims"]
                ],
            }

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        project.documents[1].sections = project.documents[1].sections[:1]
        project.requirements = [
            Requirement(
                id=f"r{i}",
                title="Capacity",
                source="manual",
                text=f"Capacity requirement {i}. " * 20,
            )
            for i in range(40)
        ]
        runner = StructuredTaskRunner(project, model, store)
        fragments = document_fragments(project.documents[1], 4096)
        await extract_claims(project, runner, fragments)
        await route_claims(project, runner)
        assert model.extractions == 1 and model.routes > 1
        assert len(project.analysis.claims) == 6
        assert all(ids == [fragments[0].id] for ids in project.analysis.candidate_graph.values())
        assert {c.claim_kind for c in project.analysis.claims} == {
            "assertion",
            "limitation",
            "option",
            "exclusion",
            "deviation",
            "cross_reference",
        }
        assert any(r.requirement_ids == [] for r in project.analysis.claim_routes)
        project.requirements[0].text += " Changed material."
        before = model.routes
        await route_claims(project, runner)
        assert model.extractions == 1 and model.routes > before
        recovered = ProjectStore(tmp_path).get(project.id)
        assert recovered.analysis.claims == project.analysis.claims
        assert recovered.analysis.claim_routes == project.analysis.claim_routes

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "routes",
    [
        [],
        [{"claim_id": "foreign", "requirement_ids": []}],
        [{"claim_id": "c", "requirement_ids": ["foreign"]}],
        [{"claim_id": "c", "requirement_ids": ["r", "r"]}],
    ],
)
def test_route_coverage_and_foreign_ids_fail_closed(routes):
    response = ClaimRoutingResponse(
        complete=True, routes=[{**r, "rationale": "Checked."} for r in routes]
    )
    with pytest.raises(ValueError):
        validate_routes(response, [{"id": "c"}], [{"id": "r"}])


@pytest.mark.parametrize("claim_count", [1, 6])
def test_output_subdivision_reduces_required_claim_rows_first(tmp_path, claim_count):
    class Model:
        def __init__(self):
            self.calls = []

        async def run_structured_task(self, kind, payload, *_):
            assert kind == "claim_routing"
            claims, requirements = payload["claims"], payload["requirements"]
            self.calls.append((len(claims), len(requirements)))
            # Output expansion on the claim axis; a single very broad claim can
            # still require splitting its requirement links as the final fallback.
            if len(claims) > 3 or (claim_count == 1 and len(requirements) > 2):
                return {
                    "complete": True,
                    "routes": [
                        {
                            "claim_id": claims[0]["id"],
                            "requirement_ids": [],
                            "rationale": "x" * 20000,
                        }
                    ],
                }
            return {
                "complete": True,
                "routes": [
                    {
                        "claim_id": c["id"],
                        "requirement_ids": [r["id"] for r in requirements],
                        "rationale": "Potentially relevant to each supplied requirement.",
                    }
                    for c in claims
                ],
            }

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        project.requirements = [
            Requirement(id=f"r{i}", title="Capacity", text="Capacity required.", source="manual")
            for i in range(4)
        ]
        fragment = document_fragments(project.documents[1], 4096)[0]
        project.analysis.claims = [
            OfferClaim(
                id=f"c{i}",
                text=fragment.text,
                fragment_ids=[fragment.id],
                scope="local",
                evidence=[
                    SourceCitation(
                        document_id=fragment.document_id,
                        section_id=fragment.section_id,
                        quote=fragment.text,
                    )
                ],
            )
            for i in range(claim_count)
        ]
        await route_claims(project, StructuredTaskRunner(project, model, store))
        assert model.calls == (
            [(6, 4), (3, 4), (3, 4)] if claim_count == 6 else [(1, 4), (1, 2), (1, 2)]
        )
        for claim in project.analysis.claims:
            links = [
                requirement_id
                for route in project.analysis.claim_routes
                if route.claim_id == claim.id
                for requirement_id in route.requirement_ids
            ]
            assert sorted(links) == ["r0", "r1", "r2", "r3"]
        assert all(ids == [fragment.id] for ids in project.analysis.candidate_graph.values())

    asyncio.run(scenario())
