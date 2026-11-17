import asyncio
import json
from types import SimpleNamespace

import pytest

from app.evidence_models import MappingResponse
from app.models import Project, Run
from app.store import ProjectStore
from app.structured_tasks import IncompleteTaskError, StructuredTaskRunner


class UsageClient:
    def __init__(self, output=1000, reasoning=900, events=1, size=9000, finish="stop"):
        self.output, self.reasoning, self.events = output, reasoning, events
        self.text = json.dumps({"complete": True, "criterion_ids": [], "rationale": "x" * size})
        self.finish, self.calls, self.fail_first = finish, 0, False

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
                                input_tokens=100,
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
        # Sized for the calibrated-v1 estimate these output-limit cases were built on.
        run=Run(
            status="running",
            model="sdk-fixture",
            output_tokens=4096,
            job_input_tokens=16000,
            budget_strategy="calibrated-v1",
        ),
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
        operation = runner.run("test", "Budget test", {}, MappingResponse)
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
    monkeypatch.setattr("app.structured_tasks.retry_delay", lambda *_: 0)

    async def scenario():
        p, client = project(), UsageClient(output=13000, reasoning=12000)
        client.fail_first = True
        runner = StructuredTaskRunner(p, client, ProjectStore(tmp_path))
        _, key = await runner.run("test", "Budget test", {}, MappingResponse)
        job = p.analysis.jobs[key]
        assert client.calls == job.attempts == 2
        assert job.output_tokens == 26000 and job.reasoning_tokens == 24000
        assert job.response_tokens == 1000 and job.status == "completed"

    asyncio.run(scenario())


def test_legacy_estimated_rejection_can_be_retried_with_observed_usage(tmp_path):
    async def scenario():
        p, store = project(), ProjectStore(tmp_path)
        old = StructuredTaskRunner(p, UsageClient(reasoning=None), store)
        with pytest.raises(IncompleteTaskError):
            await old.run("test", "Budget test", {}, MappingResponse)
        job = next(iter(p.analysis.jobs.values()))
        job.output_budget_policy = "estimated-v1"
        store.save(p)
        client = UsageClient()
        current = StructuredTaskRunner(p, client, store)
        _, key = await current.run("test", "Budget test", {}, MappingResponse)
        assert client.calls == 1 and p.analysis.jobs[key].attempts == 2
        assert p.analysis.jobs[key].status == "completed"

    asyncio.run(scenario())
