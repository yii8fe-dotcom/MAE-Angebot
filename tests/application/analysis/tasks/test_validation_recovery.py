import asyncio

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.retrieval import validate_citations
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import (
    IncompleteTaskError,
    ProviderTaskError,
    StaleTaskError,
    TaskValidationError,
)
from app.domain.evidence_models import CriteriaMappingResponse, PacketAssessment, SourceFragment
from tests.application.analysis.tasks.test_output_budget import project


@pytest.mark.parametrize("failure", ["schema", "id", "citation"])
def test_one_strict_correction_is_auditable_coalesced_and_cached(tmp_path, failure):
    text = "Original *quoted* text."
    fragment = SourceFragment(
        id="f",
        document_id="d",
        section_id="s",
        kind="offer",
        label="Source",
        text=text,
        start=0,
        end=len(text),
    )

    class Model:
        def __init__(self):
            self.payloads = []

        async def run_structured_task(self, _kind, payload, *_):
            self.payloads.append(payload)
            await asyncio.sleep(0)
            valid = "_validation_retry" in payload
            if failure == "citation":
                return {
                    "complete": True,
                    "status": "fulfilled",
                    "rationale": "Source checked.",
                    "evidence": [
                        {
                            "document_id": "d",
                            "section_id": "s",
                            "quote": text if valid else text.replace("quoted", "invented"),
                        }
                    ],
                }
            result = {"complete": True, "rows": [{"id": "allowed", "matches": []}]}
            if not valid:
                if failure == "schema":
                    result.pop("rows")
                else:
                    result["rows"][0]["id"] = "foreign"
            return result

    def validate(result):
        if failure == "citation":
            validate_citations(result.evidence, [fragment])
        elif [row.id for row in result.rows] != ["allowed"]:
            raise ValueError("Foreign criterion ID.")

    async def scenario():
        p, model, store = project(), Model(), ProjectStore(tmp_path)
        runner = StructuredTaskRunner(p, model, store)
        response_model = PacketAssessment if failure == "citation" else CriteriaMappingResponse
        payload = {"source_fragments": [fragment.model_dump()]}

        async def run(target):
            return await target.run(
                "test", "Check original sources.", payload, response_model, validate
            )

        first, duplicate = await asyncio.gather(run(runner), run(runner))
        assert first == duplicate
        assert len(model.payloads) == 2
        parent = next(j for j in p.analysis.jobs.values() if j.status == "failed")
        child = p.analysis.jobs[first[1]]
        assert parent.provider_error_category == "validation" and parent.result is None
        assert child.status == "completed" and child.id != parent.id
        assert model.payloads[1]["_validation_retry"]["parent_job"] == parent.id
        assert model.payloads[0]["source_fragments"] == model.payloads[1]["source_fragments"]
        recovered_store = ProjectStore(tmp_path)
        recovered = recovered_store.get(p.id)
        assert await run(StructuredTaskRunner(recovered, model, recovered_store)) == first
        assert len(model.payloads) == 2

    asyncio.run(scenario())


def test_second_invalid_answer_fails_closed_without_a_third_call(tmp_path):
    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            return {"complete": True, "rows": [{"id": "foreign", "matches": []}]}

    def reject(_):
        raise ValueError("Foreign criterion ID.")

    async def scenario():
        p, model = project(), Model()
        runner = StructuredTaskRunner(p, model, ProjectStore(tmp_path))
        with pytest.raises(TaskValidationError, match="Foreign"):
            await runner.run("test", "Check IDs.", {}, CriteriaMappingResponse, reject)
        assert model.calls == 2
        assert len(p.analysis.jobs) == 2
        assert all(j.status == "failed" and j.result is None for j in p.analysis.jobs.values())

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error_type", [IncompleteTaskError, StaleTaskError, ProviderTaskError, asyncio.CancelledError]
)
def test_non_validation_failures_do_not_enter_correction_path(tmp_path, error_type):
    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            return {"complete": True, "rows": []}

    def fail(_):
        raise error_type("Stopped.")

    async def scenario():
        p, model = project(), Model()
        with pytest.raises(error_type):
            await StructuredTaskRunner(p, model, ProjectStore(tmp_path)).run(
                "test", "Check input.", {}, CriteriaMappingResponse, fail
            )
        assert model.calls == 1
        assert len(p.analysis.jobs) == 1
        assert all(j.provider_error_category != "validation" for j in p.analysis.jobs.values())

    asyncio.run(scenario())
