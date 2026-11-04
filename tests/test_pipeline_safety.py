import asyncio
from collections import Counter

import pytest
from test_evidence_pipeline import FakeModel, RoutingModel, fixture_project

from app.conditions import aggregate_conditions, validate_plan
from app.evidence_models import ConditionPacket, ConditionPlanResponse, PacketAssessment
from app.evidence_pipeline import aggregate_packets, run_evidence_pipeline
from app.store import ProjectStore


def packet(statuses, section="p1"):
    return ConditionPacket(
        complete=True,
        requirement_id="req",
        condition_results=[
            {
                "complete": True,
                "condition_id": f"req:c{i}",
                "status": status,
                "rationale": f"Condition {i} evidence in {section}.",
                "evidence": []
                if status == "not_evidenced"
                else [
                    {
                        "document_id": "offer",
                        "section_id": section,
                        "quote": f"Original evidence {i} {section}",
                    }
                ],
            }
            for i, status in enumerate(statuses, 1)
        ],
    )


@pytest.mark.parametrize(
    "parts,expected",
    [
        ([["fulfilled", "fulfilled", "not_fulfilled"]], "not_fulfilled"),
        ([["fulfilled", "not_evidenced"], ["not_evidenced", "fulfilled"]], "fulfilled"),
        ([["fulfilled", "not_evidenced"]], "partial"),
        ([["not_evidenced", "not_evidenced"]], "not_evidenced"),
        ([["fulfilled"], ["not_fulfilled"]], "contradictory"),
        ([["partial", "not_fulfilled"]], "not_fulfilled"),
        ([["fulfilled"], ["partial"]], "partial"),
    ],
)
def test_condition_reduction(parts, expected):
    result = aggregate_conditions([packet(statuses, f"p{i}") for i, statuses in enumerate(parts)])
    assert result["status"] == expected
    assert len(result["condition_results"]) == len(parts[0])


def test_legacy_partial_cannot_mask_explicit_failure():
    parts = [
        PacketAssessment(
            complete=True, status=s, rationale="Original packet evidence.", evidence=[]
        )
        for s in ("partial", "not_fulfilled")
    ]
    assert aggregate_packets(parts)["status"] == "not_fulfilled"


def test_condition_plan_cannot_drop_or_reword_source_and_or_is_preserved():
    text = "A oder B; zusätzlich C."
    validate_plan(
        ConditionPlanResponse(complete=True, segments=["A oder B; ", "zusätzlich C."]), text
    )
    for segments in (["A", "C"], ["A und B; zusätzlich C."], ["", text]):
        with pytest.raises(ValueError):
            validate_plan(ConditionPlanResponse(complete=True, segments=segments), text)


def test_missing_condition_is_not_silently_accepted():
    with pytest.raises(ValueError):
        aggregate_conditions([packet(["fulfilled", "fulfilled"]), packet(["fulfilled"])])


def test_positive_targeted_routing_miss_gets_independent_scan_and_full_comparison(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.requirements[0].priority = "Soll"
        model = RoutingModel()
        assert await run_evidence_pipeline(project, model, store)
        counts = Counter(k for k, _, _ in model.calls)
        assert counts["positive_safety"] == 1
        assert counts["comparison"] == 2
        assert project.results[0].status == "contradictory"
        assert project.analysis.metrics["full_fallbacks"] == 1
        assert any(c.phase == "safety" for c in project.analysis.coverage.values())

    asyncio.run(scenario())


def test_mandatory_routing_miss_uses_full_original_bundle(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        model = RoutingModel()
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0].status == "contradictory"
        counts = Counter(k for k, _, _ in model.calls)
        assert counts["comparison"] == 1 and counts["positive_safety"] == 0

    asyncio.run(scenario())


def test_requirements_reroute_without_reextracting_claims_and_stage_resume_skips(tmp_path):
    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        before = Counter(k for k, _, _ in model.calls)
        assert await run_evidence_pipeline(project, model, store)
        assert Counter(k for k, _, _ in model.calls) == before
        assert project.analysis.metrics["stage_cache_hits"] >= 6
        project.requirements[0].text += " Einschließlich Material X."
        assert await run_evidence_pipeline(project, model, store)
        after = Counter(k for k, _, _ in model.calls)
        assert before["claim_extraction"] == after["claim_extraction"]
        assert after["claim_routing"] > before["claim_routing"]
        assert after["comparison"] > before["comparison"]

    asyncio.run(scenario())


@pytest.mark.parametrize("comparison_misses_exception", [False, True])
def test_material_x_30_vs_20_never_survives_as_positive(tmp_path, comparison_misses_exception):
    class Model(RoutingModel):
        async def run_structured_task(self, kind, payload, schema, model):
            if kind in {"claim_extraction", "claim_routing", "comparison", "positive_safety"}:
                # Reuse the routing-miss simulator with the actual business example.
                import copy

                proxy = copy.deepcopy(payload)
                for f in proxy.get("source_fragments", []):
                    f["text"] = f["text"].replace("20 units/hour", "12 Sekunden")
                for c in proxy.get("claims", []):
                    c["text"] = c["text"].replace("20 units/hour", "12 Sekunden")
                    if c["text"].startswith("Machine reaches"):
                        c["text"] += " Dauerbetrieb"
                answer = await super().run_structured_task(kind, proxy, schema, model)
                import json

                answer = json.loads(json.dumps(answer).replace("12 Sekunden", "20 units/hour"))
                if kind == "comparison" and comparison_misses_exception:
                    for c in answer["condition_results"]:
                        c["status"] = "fulfilled"
                return answer
            return await super().run_structured_task(kind, payload, schema, model)

    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), Model()
        project.requirements[0].priority = "Soll"
        project.requirements[0].text = "Machine must reach 30 units/hour including material type X."
        project.documents[1].sections[0].text = "Machine reaches 30 units/hour."
        project.documents[1].sections[
            1
        ].text = "For material type X, maximum output is 20 units/hour."
        assert await run_evidence_pipeline(project, model, store)
        result = project.results[0]
        assert result.status == ("partial" if comparison_misses_exception else "contradictory")
        assert any("20 units/hour" in e.quote for e in result.evidence)
        if comparison_misses_exception:
            assert result.clarification

    asyncio.run(scenario())


def test_invalidated_completeness_flags_are_restored_from_durable_jobs(tmp_path):
    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        calls = len(model.calls)
        project.analysis.reference_complete = project.analysis.offers_complete = False
        assert await run_evidence_pipeline(project, model, store)
        assert project.analysis.reference_complete and project.analysis.offers_complete
        assert len(model.calls) == calls
        assert all(
            stage.dependencies
            for key, stage in project.analysis.stages.items()
            if key != "document_structuring"
        )

    asyncio.run(scenario())


def test_changed_derived_result_is_not_blessed_by_a_new_stage_receipt(tmp_path):
    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        calls = len(model.calls)
        project.results[0].status = "fulfilled"
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0].status == "contradictory"
        assert len(model.calls) == calls

    asyncio.run(scenario())


def test_system_policy_change_invalidates_pair_cache_even_when_sources_match(tmp_path, monkeypatch):
    async def scenario():
        from app import structured_tasks

        project, store, model = fixture_project(), ProjectStore(tmp_path), FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        before = Counter(k for k, _, _ in model.calls)
        monkeypatch.setattr(
            structured_tasks, "SYSTEM", structured_tasks.SYSTEM + " Revised policy."
        )
        assert await run_evidence_pipeline(project, model, store)
        assert Counter(k for k, _, _ in model.calls)["comparison"] > before["comparison"]

    asyncio.run(scenario())


def test_malformed_json_does_not_claim_coverage_or_split_without_limit_evidence(tmp_path):
    class Model(FakeModel):
        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "reference" and len(payload["source_fragments"][0]["text"].encode()) > 256:
                return '{"complete":true,"requirements":['
            return await super().run_structured_task(kind, payload, schema, model)

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        source = project.documents[0].sections[0]
        source.text *= 15
        assert await run_evidence_pipeline(project, Model(), store)
        assert not any(c.phase == "reference" for c in project.analysis.coverage.values())
        failed = [j for j in project.analysis.jobs.values() if j.kind == "reference"]
        assert len(failed) == 2 and all(j.response_failure_reason == "json_invalid" for j in failed)
        assert not project.analysis.reference_complete
        assert any(
            i.phase == "reference_extraction" and i.status == "failed"
            for i in project.analysis.processing_issues.values()
        )

    asyncio.run(scenario())
