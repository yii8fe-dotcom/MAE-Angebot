import asyncio

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.criterion_mapping import map_requirements, mapping_batches
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import AtomicRequirementRecord
from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project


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


def unmapped(identifier):
    return {"id": identifier, "matches": [], "unmapped_reason": "No matching definition."}


@pytest.mark.parametrize(
    "bad", [None, "foreign criterion", "schema", "missing", "duplicate", "empty"]
)
def test_packets_keep_valid_rows_and_request_only_missing_ids(tmp_path, bad):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        requirements = [atomic().model_copy(update={"id": str(i)}) for i in range(30)]
        calls = []

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                requested = payload["requirements"]
                assert list(payload) == ["criteria", "requirements"]
                assert all(
                    set(r)
                    == {"id", "title", "text", "conditions", "priority", "comparison_uncertainty"}
                    for r in requested
                )
                ids = [r["id"] for r in requested]
                calls.append((kind, ids))
                rows = [unmapped(i) for i in ids if i != "7"]
                if "7" in ids:
                    row = {
                        "id": "7",
                        "matches": [
                            {"criterion_id": i, "rationale": "Fits."} for i in ("c0", "c1")
                        ],
                    }
                    if kind == "mapping" and bad:
                        if bad == "foreign criterion":
                            row["matches"][0]["criterion_id"] = "unknown"
                        if bad == "schema":
                            row["matches"][0]["rationale"] = []
                        if bad == "duplicate":
                            rows.append(row)
                        if bad == "empty":
                            row["matches"] = []
                    if kind != "mapping" or bad != "missing":
                        rows.append(row)
                rows.append(unmapped("not-requested"))
                return {"complete": True, "rows": rows}

        model = Model()
        records, complete = await map_requirements(
            StructuredTaskRunner(project, model, store), requirements, candidates()
        )
        assert [ids for kind, ids in calls if kind == "mapping"] == [
            [str(i) for i in range(15)],
            [str(i) for i in range(15, 30)],
        ]
        assert [ids for kind, ids in calls if kind != "mapping"] == ([["7"]] if bad else [])
        assert complete == {r.id for r in requirements}
        assert len(records) == 31
        assert {r.criterion_id for r in records if r.requirement_id == "7"} == {"c0", "c1"}
        assert all(r.criterion_id is None for r in records if r.requirement_id != "7")
        assert all(
            r.rationale and r.job_id in project.analysis.jobs and r.candidate_fingerprint
            for r in records
        )
        prior = list(calls)
        restored_store = ProjectStore(tmp_path)
        again = await map_requirements(
            StructuredTaskRunner(restored_store.get(project.id), model, restored_store),
            requirements,
            candidates(),
        )
        assert again == (records, complete) and calls == prior

    asyncio.run(scenario())


def test_rejected_rows_remain_open_and_only_pending_rows_retry_after_reload(tmp_path):
    from app.domain.processing_issues import open_issues

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        calls = []

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                ids = [r["id"] for r in payload["requirements"]]
                calls.append(ids)
                return {"complete": True, "rows": [unmapped(ids[0])]}

        model = Model()
        requirements = [atomic().model_copy(update={"id": str(i)}) for i in range(3)]
        _, complete = await map_requirements(
            StructuredTaskRunner(project, model, store), requirements, candidates()
        )
        assert calls == [["0", "1", "2"], ["1", "2"]] and complete == {"0", "1"}
        [issue] = open_issues(project, "criterion_mapping")
        assert issue.requirement_id == issue.unit_key == "2" and issue.job_id
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        _, complete = await map_requirements(
            StructuredTaskRunner(project, model, store), requirements, candidates()
        )
        assert calls[2:] == [["2"]] and complete == {"0", "1", "2"}
        assert not open_issues(project)

    asyncio.run(scenario())


def test_fallback_covers_all_criteria_without_prefilter(tmp_path):
    runner = StructuredTaskRunner(fixture_project(), None, ProjectStore(tmp_path))
    definitions = candidates()
    for c in definitions:
        c["explanation"] *= 100
    batches = mapping_batches(runner, [{"id": "r"}], definitions)
    assert 1 < len(batches) < 40
    assert sorted(c["id"] for b in batches for c in b) == sorted(c["id"] for c in definitions)


def test_input_budget_limits_packet_and_isolates_oversized_requirement(tmp_path):
    from app.domain.processing_issues import open_issues

    async def scenario():
        project = fixture_project()
        project.run.job_input_tokens = 6500
        requirements = [
            atomic().model_copy(update={"id": str(i), "text": "x" * (10000 if i == 3 else 650)})
            for i in range(9)
        ]
        calls = []

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                ids = [r["id"] for r in payload["requirements"]]
                calls.append(ids)
                return {"complete": True, "rows": [unmapped(i) for i in ids]}

        records, valid = await map_requirements(
            StructuredTaskRunner(project, Model(), ProjectStore(tmp_path)),
            requirements,
            candidates(2),
        )
        expected = [r.id for r in requirements if r.id != "3"]
        assert [i for group in calls for i in group] == expected
        assert len(calls) > 1 and any(len(group) > 1 for group in calls)
        assert valid == {r.requirement_id for r in records} == set(expected)
        assert [issue.requirement_id for issue in open_issues(project)] == ["3"]

    asyncio.run(scenario())


def test_observed_output_overflow_subdivides_without_losing_matches(tmp_path):
    class Model:
        async def run_structured_task(self, kind, payload, schema, model):
            batch = payload["criteria"]
            if len(batch) > 10:
                row = {**unmapped("r"), "unmapped_reason": "x" * 20000}
            else:
                row = {
                    "id": "r",
                    "matches": [{"criterion_id": c["id"], "rationale": "Match."} for c in batch],
                }
            return {"complete": True, "rows": [row]}

    async def scenario():
        runner = StructuredTaskRunner(fixture_project(), Model(), ProjectStore(tmp_path))
        records, valid = await map_requirements(runner, [atomic()], candidates())
        assert valid == {"r"}
        assert {r.criterion_id for r in records} == {c["id"] for c in candidates()}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change", ["model", "effort", "context", "requirement", "profile", "definition"]
)
def test_mapping_model_and_factual_payload_determine_job_reuse(tmp_path, change):
    class Model:
        def __init__(self):
            self.calls = []

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls.append(model)
            return {"complete": True, "rows": [unmapped("r")]}

    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), Model()
        project.run.mapping_model = "economical-mapping-model"
        project.run.mapping_context_tokens = 200000
        project.run.mapping_input_tokens = 127808
        project.run.mapping_output_tokens = 64000
        requirement, profile, criteria = atomic(), "profile-a", candidates()

        async def classify():
            records, _ = await map_requirements(
                StructuredTaskRunner(project, model, store, role="mapping"),
                [requirement],
                criteria,
                profile,
            )
            return records[0]

        first = await classify()
        if change == "model":
            project.run.mapping_model = "alternative-mapping-model"
        elif change == "effort":
            project.run.mapping_reasoning_effort = "low"
        elif change == "context":
            project.run.mapping_context_tier = "long_context"
        elif change == "requirement":
            requirement.text += " Including material X."
        elif change == "definition":
            criteria[0]["explanation"] += " Different scope."
        else:
            profile = "profile-b"
        second = await classify()
        assert len(model.calls) == (1 if change == "profile" else 2)
        assert model.calls[0] == "economical-mapping-model"
        assert project.run.model == "offline-fixture"
        if change == "profile":
            assert first.candidate_fingerprint != second.candidate_fingerprint

    asyncio.run(scenario())
