"""Many requirements share one mapping call; every requirement still gets its own judgment."""

import asyncio

import pytest
from test_criterion_mapping import candidates
from test_evidence_pipeline import fixture_project

from app.budgeting import BudgetExceededError
from app.criterion_mapping import MAPPING_BATCH_SIZE, map_batch, validate_batch_mapping
from app.evidence_models import AtomicRequirementRecord, BatchMappingResponse
from app.store import ProjectStore
from app.structured_tasks import StructuredTaskRunner


def requirement(index):
    text = f"Die Anlage muss Eigenschaft {index} erfüllen."
    return AtomicRequirementRecord(
        id=f"r{index:03d}",
        title=f"Eigenschaft {index}",
        text=text,
        evidence=[{"document_id": "ref", "section_id": f"p{index}", "quote": text}],
    )


def answer(payload, drop=None):
    return {
        "complete": True,
        "requirements": [
            {
                "requirement_id": r["id"],
                "matches": [{"criterion_id": "c1", "rationale": "Passende Definition."}]
                if int(r["id"][1:]) % 2
                else [],
                "unmapped_reason": "" if int(r["id"][1:]) % 2 else "Keine passende Definition.",
            }
            for r in payload["requirements"]
            if r["id"] != drop
        ],
    }


class Model:
    def __init__(self, drop_once=None):
        self.calls = []
        self.drop_once = drop_once

    async def run_structured_task(self, kind, payload, schema, model):
        self.calls.append((kind, payload))
        drop = None
        if self.drop_once and "_validation_retry" not in payload:
            drop, self.drop_once = self.drop_once, None
        return answer(payload, drop)


def run(tmp_path, model, atomics, criteria=None):
    runner = StructuredTaskRunner(fixture_project(), model, ProjectStore(tmp_path))
    return asyncio.run(map_batch(runner, atomics, criteria or candidates(8)))


def test_twenty_requirements_take_one_call_and_keep_individual_results(tmp_path):
    model = Model()
    atomics = [requirement(i) for i in range(20)]
    records = run(tmp_path, model, atomics)
    assert [len(p["requirements"]) for _, p in model.calls] == [20]
    assert set(records) == {a.id for a in atomics}
    assert [r.criterion_id for r in records["r001"]] == ["c1"]
    assert records["r002"][0].criterion_id is None
    assert records["r002"][0].rationale == "Keine passende Definition."


def test_pipeline_splits_the_catalogue_into_batches_of_the_configured_size(tmp_path):
    """The pipeline sends MAPPING_BATCH_SIZE requirements per call."""
    model = Model()
    atomics = [requirement(i) for i in range(60)]
    runner = StructuredTaskRunner(fixture_project(), model, ProjectStore(tmp_path))

    async def scenario():
        return [
            await map_batch(runner, atomics[i : i + MAPPING_BATCH_SIZE], candidates(8))
            for i in range(0, len(atomics), MAPPING_BATCH_SIZE)
        ]

    asyncio.run(scenario())
    assert [len(p["requirements"]) for _, p in model.calls] == [25, 25, 10]
    assert all(kind == "mapping_batch" for kind, _ in model.calls)


def test_a_missing_requirement_is_corrected_with_precise_feedback(tmp_path):
    model = Model(drop_once="r003")
    records = run(tmp_path, model, [requirement(i) for i in range(5)])
    assert len(model.calls) == 2 and "r003" in records
    feedback = model.calls[1][1]["_validation_retry"]["errors"][0]
    assert feedback["field"][:2] == ["requirements", "requirement_id"]


def test_validation_rejects_unknown_criteria_per_entry():
    atomics = [requirement(1), requirement(2)]
    response = BatchMappingResponse.model_validate(
        {
            "complete": True,
            "requirements": [
                {"requirement_id": "r001", "matches": [], "unmapped_reason": "Keine."},
                {
                    "requirement_id": "r002",
                    "matches": [{"criterion_id": "erfunden", "rationale": "x"}],
                },
            ],
        }
    )
    with pytest.raises(ValueError) as error:
        validate_batch_mapping(response, atomics, candidates(8))
    assert error.value.validation_feedback[0]["field"][:2] == ["requirements", 1]


def test_overflow_halves_the_batch_and_a_single_requirement_uses_the_old_path(
    tmp_path, monkeypatch
):
    model = Model()
    original = StructuredTaskRunner.run

    async def limited(self, kind, instruction, payload, *args, **kwargs):
        if kind == "mapping_batch" and len(payload["requirements"]) > 2:
            raise BudgetExceededError("Zu groß.")
        return await original(self, kind, instruction, payload, *args, **kwargs)

    monkeypatch.setattr(StructuredTaskRunner, "run", limited)

    class Single(Model):
        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "mapping":
                self.calls.append((kind, payload))
                return {"complete": True, "matches": [], "unmapped_reason": "Keine."}
            return await super().run_structured_task(kind, payload, schema, model)

    model = Single()
    records = run(tmp_path, model, [requirement(i) for i in range(5)])
    assert set(records) == {f"r{i:03d}" for i in range(5)}
    sizes = [len(p["requirements"]) if k == "mapping_batch" else 1 for k, p in model.calls]
    # 5 -> 2 + 3 -> 2 + (1 + 2); the lone requirement takes the single-requirement path.
    assert sorted(sizes) == [1, 2, 2]
    assert [k for k, _ in model.calls].count("mapping") == 1


def test_a_batch_that_stays_invalid_is_halved_down_to_single_requirements(tmp_path):
    """One persistently bad batch answer must not leave 25 requirements unmapped."""

    class Stubborn:
        def __init__(self):
            self.calls = []

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls.append((kind, payload))
            if kind == "mapping_batch":
                # Always drops one requirement, also in the correction.
                return answer(payload, drop=payload["requirements"][0]["id"])
            return {
                "complete": True,
                "matches": [{"criterion_id": "c1", "rationale": "Passende Definition."}],
                "unmapped_reason": "",
            }

    model = Stubborn()
    atomics = [requirement(i) for i in range(4)]
    records = run(tmp_path, model, atomics)
    assert set(records) == {a.id for a in atomics}
    assert all(r[0].criterion_id == "c1" for r in records.values())
    # 4 -> 2 + 2 -> 1+1+1+1: batches (each with one correction), then single mappings.
    kinds = [kind for kind, _ in model.calls]
    assert kinds.count("mapping") == 4
