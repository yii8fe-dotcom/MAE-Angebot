import asyncio
import json
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.prompts.prompt_registry import PROMPTS
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import IncompleteTaskError
from app.application.analysis.tasks.task_prompts import make_prompt
from app.domain.evidence_models import CriteriaMappingResponse, ReferenceResponse
from app.domain.models import Project, Run
from app.infrastructure.budgeting import BudgetExceededError


class UsageClient:
    def __init__(self, output=1000, reasoning=900, events=1, size=11000, finish="stop"):
        self.output, self.reasoning, self.events = output, reasoning, events
        self.text = json.dumps(
            {"complete": True, "rows": [{"id": "r", "matches": [], "unmapped_reason": "x" * size}]}
        )
        self.finish, self.calls, self.fail_first = finish, 0, False
        self.input_tokens = 100

    async def create_session(self, **options):
        owner = self

        class Session:
            async def send_and_wait(self, *_args, **_kwargs):
                owner.calls += 1
                for _ in range(owner.events):
                    options["on_event"](
                        SimpleNamespace(
                            type=SimpleNamespace(value="assistant.usage"),
                            data=SimpleNamespace(
                                input_tokens=owner.input_tokens,
                                output_tokens=owner.output,
                                reasoning_tokens=owner.reasoning,
                                finish_reason=owner.finish,
                            ),
                        )
                    )
                if owner.fail_first and owner.calls == 1:
                    raise RuntimeError("503 temporary outage")
                return SimpleNamespace(data=SimpleNamespace(content=owner.text))

            async def abort(self):
                pass

            async def disconnect(self):
                pass

        return Session()


def project():
    return Project(
        name="Observed output budget",
        is_demo=False,
        documents=[],
        requirements=[],
        suppliers=[],
        run=Run(status="running", model="sdk-fixture", output_tokens=4096, job_input_tokens=16000),
    )


@pytest.mark.parametrize(
    "options, accepted",
    [
        ({}, True),
        ({"output": 6000, "reasoning": 0}, False),
        ({"reasoning": None}, False),
        ({"reasoning": 1100}, False),
        ({"reasoning": 1000}, False),
        ({"events": 2}, False),
        ({"size": 18000}, False),
        ({"size": 20, "finish": "length"}, False),
    ],
)
def test_observed_response_budget_retains_byte_limit_and_safe_fallback(tmp_path, options, accepted):
    async def scenario():
        p, client = project(), UsageClient(**options)
        runner = StructuredTaskRunner(p, client, ProjectStore(tmp_path))
        operation = runner.run("test", "Budget test", {}, CriteriaMappingResponse)
        if accepted:
            _, key = await operation
            job = p.analysis.jobs[key]
            assert job.response_tokens == 100
            assert job.output_tokens_bound > runner.budget.output_tokens
            assert job.output_tokens == 1000 and job.reasoning_tokens == 900
            assert job.status == "completed"
        else:
            with pytest.raises(IncompleteTaskError):
                await operation
            assert all(j.result is None and j.status == "failed" for j in p.analysis.jobs.values())

    asyncio.run(scenario())


def test_retry_usage_totals_do_not_replace_final_response_size(tmp_path, monkeypatch):
    monkeypatch.setattr("app.application.analysis.tasks.structured_tasks.retry_delay", lambda *_: 0)

    async def scenario():
        p, client = project(), UsageClient(output=13000, reasoning=12000)
        client.fail_first = True
        runner = StructuredTaskRunner(p, client, ProjectStore(tmp_path))
        _, key = await runner.run("test", "Budget test", {}, CriteriaMappingResponse)
        job = p.analysis.jobs[key]
        assert client.calls == job.attempts == 2
        assert job.output_tokens == 26000 and job.reasoning_tokens == 24000
        assert job.response_tokens == 1000 and job.status == "completed"

    asyncio.run(scenario())


def test_input_feedback_uses_individual_calls_and_survives_runner_recreation(tmp_path):
    async def scenario():
        p, store, client = project(), ProjectStore(tmp_path), UsageClient(events=2, size=50)
        runner = StructuredTaskRunner(p, client, store)
        client.input_tokens = 6500
        _, key = await runner.run("test", "Estimate input", {}, CriteriaMappingResponse)
        job = p.analysis.jobs[key]
        assert job.input_tokens_bound < client.input_tokens
        assert job.input_tokens == client.input_tokens * 2
        restored_store = ProjectStore(tmp_path)
        restored = StructuredTaskRunner(restored_store.get(p.id), client, restored_store)
        before = restored.budget.check_input(job.prompt)
        assert client.input_tokens <= before <= client.input_tokens + 1
        client.input_tokens = 100
        _, next_key = await restored.run(
            "test", "Estimate input", {"n": 1}, CriteriaMappingResponse
        )
        assert restored.project.analysis.jobs[next_key].input_tokens_bound >= before
        assert restored.budget.check_input(job.prompt) == before
        assert (
            StructuredTaskRunner(project(), client, store).budget.check_input(job.prompt)
            == job.input_tokens_bound
        )

    asyncio.run(scenario())


def test_queued_job_uses_feedback_before_sending(tmp_path):
    class YieldingClient(UsageClient):
        async def create_session(self, **options):
            await asyncio.sleep(0)
            return await super().create_session(**options)

    async def scenario():
        client = YieldingClient(size=30)
        client.input_tokens = 10000
        runner = StructuredTaskRunner(project(), client, ProjectStore(tmp_path))
        first, second = await asyncio.gather(
            runner.run("test", "Estimate input", {}, CriteriaMappingResponse),
            runner.run("test", "Estimate input", {"text": "a" * 30000}, CriteriaMappingResponse),
            return_exceptions=True,
        )
        assert first[0].complete and isinstance(second, BudgetExceededError)
        assert client.calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("version", ["prompt", "system"])
def test_version_change_creates_new_job_for_identical_prompt(tmp_path, monkeypatch, version):
    async def scenario():
        p, client = project(), UsageClient()
        runner = StructuredTaskRunner(p, client, ProjectStore(tmp_path))
        _, first = await runner.run("mapping", "Map", {}, CriteriaMappingResponse)
        if version == "prompt":
            monkeypatch.setitem(PROMPTS, "mapping", ("new", PROMPTS["mapping"][1]))
        else:
            monkeypatch.setattr(
                "app.application.analysis.tasks.task_prompts.SYSTEM_POLICY_VERSION", "new"
            )
        _, second = await runner.run("mapping", "Map", {}, CriteriaMappingResponse)
        assert first != second and client.calls == 2
        assert p.analysis.jobs[first].prompt == p.analysis.jobs[second].prompt

    asyncio.run(scenario())


def test_compact_schema_preserves_required_title_field(tmp_path):
    runner = StructuredTaskRunner(project(), UsageClient(), ProjectStore(tmp_path))
    body = json.loads(make_prompt("reference", "Extract", {}, ReferenceResponse, runner.budget))
    schema = body["output_schema"]
    record = schema["$defs"]["AtomicRequirementRecord"]
    assert "title" not in schema and "title" not in record
    assert "title" in record["required"]
    assert record["properties"]["title"] == {"minLength": 1, "type": "string"}
