import asyncio

import pytest
from test_evidence_pipeline import fixture_project

from app.criterion_mapping import map_atomic, mapping_batches, validate_mapping
from app.evidence_models import AtomicRequirementRecord, CriteriaMappingResponse
from app.store import ProjectStore
from app.structured_tasks import StructuredTaskRunner


def atomic():
    return AtomicRequirementRecord(
        id="r",
        title="Leistung",
        text="Mindestens 30 Einheiten pro Stunde.",
        evidence=[
            {
                "document_id": "ref",
                "section_id": "p1",
                "quote": "Mindestens 30 Einheiten pro Stunde.",
            }
        ],
    )


def candidates(n=40):
    return [
        {
            "id": f"c{i}",
            "title": f"Leistung {i}",
            "explanation": f"Definition {i}",
            "group_id": ("quality", "performance", "service", "supplier")[i % 4],
        }
        for i in range(n)
    ]


@pytest.mark.parametrize("matches", [[], ["c1"], ["c1", "c2"]])
def test_multi_label_40_criterion_job_and_audit(tmp_path, matches):
    class Model:
        calls = 0

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls += 1
            assert len(payload["criteria"]) == 40
            return {
                "complete": True,
                "matches": [
                    {"criterion_id": i, "rationale": "Overlapping definition."} for i in matches
                ],
                "unmapped_reason": "No match.",
            }

    async def scenario():
        model = Model()
        runner = StructuredTaskRunner(fixture_project(), model, ProjectStore(tmp_path))
        records = await map_atomic(runner, atomic(), candidates())
        assert model.calls == 1
        assert {r.criterion_id for r in records if r.criterion_id} == set(matches)
        assert all(r.rationale and r.job_id and r.candidate_fingerprint for r in records)
        await map_atomic(runner, atomic(), candidates())
        assert model.calls == 1
        changed = candidates()
        changed[0]["explanation"] += " Changed scope."
        await map_atomic(runner, atomic(), changed)
        assert model.calls == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("ids", [["unknown"], ["c0", "c0"]])
def test_hallucinated_or_duplicate_ids_rejected(ids):
    response = CriteriaMappingResponse(
        complete=True, matches=[{"criterion_id": i, "rationale": "Reason"} for i in ids]
    )
    with pytest.raises(ValueError):
        validate_mapping(response, candidates())


def test_fallback_covers_all_criteria_without_prefilter(tmp_path):
    runner = StructuredTaskRunner(fixture_project(), None, ProjectStore(tmp_path))
    definitions = candidates()
    for c in definitions:
        c["explanation"] *= 100
    batches = mapping_batches(runner, atomic(), definitions, "full-catalog-hash")
    assert 1 < len(batches) < 40
    assert sorted(c["id"] for b in batches for c in b) == sorted(c["id"] for c in definitions)


def test_observed_output_overflow_subdivides_without_losing_matches(tmp_path):
    class Model:
        async def run_structured_task(self, kind, payload, schema, model):
            batch = payload["criteria"]
            if len(batch) > 10:
                return {"complete": True, "matches": [], "unmapped_reason": "x" * 20000}
            return {
                "complete": True,
                "matches": [{"criterion_id": c["id"], "rationale": "Match."} for c in batch],
            }

    async def scenario():
        runner = StructuredTaskRunner(fixture_project(), Model(), ProjectStore(tmp_path))
        records = await map_atomic(runner, atomic(), candidates())
        assert {r.criterion_id for r in records} == {c["id"] for c in candidates()}

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["model", "effort", "context", "requirement", "profile"])
def test_mapping_model_is_independent_and_semantic_changes_invalidate_cache(tmp_path, change):
    class Model:
        def __init__(self):
            self.calls = []

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls.append(model)
            return {"complete": True, "matches": [], "unmapped_reason": "No matching definition."}

    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), Model()
        project.run.mapping_model = "economical-mapping-model"
        project.run.mapping_context_tokens = 200000
        project.run.mapping_input_tokens = 127808
        project.run.mapping_output_tokens = 64000
        requirement, profile = atomic(), "profile-a"
        await map_atomic(
            StructuredTaskRunner(project, model, store, role="mapping"),
            requirement,
            candidates(),
            profile,
        )
        if change == "model":
            project.run.mapping_model = "alternative-mapping-model"
        elif change == "effort":
            project.run.mapping_reasoning_effort = "low"
        elif change == "context":
            project.run.mapping_context_tier = "long_context"
        elif change == "requirement":
            requirement.text += " Including material X."
        else:
            profile = "profile-b"
        await map_atomic(
            StructuredTaskRunner(project, model, store, role="mapping"),
            requirement,
            candidates(),
            profile,
        )
        assert len(model.calls) == 2 and model.calls[0] == "economical-mapping-model"
        assert project.run.model == "offline-fixture"

    asyncio.run(scenario())


def test_empty_mapping_requires_an_auditable_reason():
    with pytest.raises(ValueError):
        validate_mapping(CriteriaMappingResponse(complete=True, matches=[]), candidates())
