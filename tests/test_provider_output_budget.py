"""Provider maximum contract: local metadata and SDK doubles, no model calls."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_copilot_models import CatalogueClient, model_fixture
from test_output_budget import UsageClient, project

from app.budgeting import PROVIDER_OUTPUT_POLICY
from app.chat import ChatError, generate_answer
from app.chat_context import AnalysisContext
from app.copilot_models import resolve_budgets
from app.demo import create_demo
from app.engine import Engine
from app.evidence_models import CriteriaMappingResponse
from app.job_diagnosis import validate_response
from app.models import Run, StartRequest
from app.store import ProjectStore
from app.structured_tasks import (
    IncompleteTaskError,
    StructuredTaskRunner,
    TaskBudget,
    TaskValidationError,
    make_prompt,
)

LIMITS = {"context_tokens": 328000, "max_prompt_tokens": 200000, "max_output_tokens": 128000}


@pytest.mark.parametrize("maximum", [8192, 32768, 128000, 300000])
def test_default_uses_reported_output_without_an_application_ceiling(maximum):
    resolved = resolve_budgets({"context_tokens": 1050000, "max_output_tokens": maximum})
    assert StartRequest(mode="copilot").output_tokens is None
    assert resolved["output_tokens"] == resolved["provider_output_tokens"] == maximum
    assert resolved["job_input_tokens"] == 80_000


def test_explicit_api_budget_above_old_32000_ceiling_is_checked_against_provider():
    request = StartRequest(mode="copilot", output_tokens=100000)
    assert (
        resolve_budgets(LIMITS, requested_output=request.output_tokens)["output_tokens"] == 100000
    )
    with pytest.raises(ValueError, match="Modellgrenze"):
        resolve_budgets(LIMITS, requested_output=128001)


@pytest.mark.parametrize("value", [None, 0, -1, True, "128000"])
def test_unreported_or_invalid_output_limit_has_no_invented_fallback(value):
    with pytest.raises(ValueError, match="keine nutzbare Ausgabegrenze"):
        resolve_budgets({**LIMITS, "max_output_tokens": value})


def test_missing_context_and_impossible_reservation_are_explicit_errors():
    with pytest.raises(ValueError, match="Gesamtkontext"):
        resolve_budgets({**LIMITS, "context_tokens": None})
    with pytest.raises(ValueError, match="nicht genügend Platz"):
        resolve_budgets({**LIMITS, "context_tokens": 8192})


def provider_project():
    current = project()
    current.run = Run(
        status="running", model="gpt-5.6-luna", reasoning_effort="medium", **resolve_budgets(LIMITS)
    )
    return current


@pytest.mark.parametrize("strategy", ["utf8-bound", "calibrated-v2"])
def test_full_prompt_reports_provider_maximum_without_hidden_byte_ceiling(strategy):
    current = provider_project()
    current.run.budget_strategy = strategy
    budget = TaskBudget.from_run(current.run)
    prompt = make_prompt(
        "mapping",
        "Map",
        {"criteria": [], "requirements": [{"id": "r"}]},
        CriteriaMappingResponse,
        budget,
    )
    body = json.loads(prompt)
    assert body["max_output_tokens"] == 128000
    assert list(body) == [
        "task",
        "instruction",
        "output_schema",
        "source_data",
        "max_output_tokens",
    ]
    assert (
        budget.check_input(prompt) + body["max_output_tokens"] + budget.reserve
        <= budget.context_tokens
    )


@pytest.mark.parametrize(
    "options, accepted",
    [
        ({"output": 42000, "reasoning": 2000}, True),
        ({"output": 129000, "reasoning": 0}, False),
        ({"reasoning": None}, True),
        ({"events": 0}, True),
        ({"events": 2}, True),
        ({"finish": "length"}, False),
    ],
)
def test_provider_answers_and_diagnostic_replay_share_output_rules(tmp_path, options, accepted):
    async def scenario():
        current, store, client = provider_project(), ProjectStore(tmp_path), UsageClient(**options)
        # A compressible complete JSON response above the old UTF-8/estimate caps.
        client.text = json.dumps(
            {
                "complete": True,
                "rows": [{"id": "r", "matches": [], "unmapped_reason": "x" * 520000}],
            }
        )
        runner = StructuredTaskRunner(current, client, store)
        operation = runner.run(
            "mapping",
            "Map",
            {"criteria": [], "requirements": [{"id": "r"}]},
            CriteriaMappingResponse,
        )
        if accepted:
            await operation
        else:
            with pytest.raises(IncompleteTaskError):
                await operation
        job = next(iter(current.analysis.jobs.values()))
        assert job.output_tokens_bound > current.run.output_tokens
        assert job.output_utf8_bytes > current.run.output_tokens * 4
        assert job.output_budget_policy == PROVIDER_OUTPUT_POLICY
        replay = validate_response(
            client.text,
            job,
            json.loads(job.prompt),
            CriteriaMappingResponse,
            {
                "response_tokens": job.response_tokens,
                "provider_output_incomplete": job.provider_output_incomplete,
            },
        )
        assert replay["valid"] is accepted
        assert (job.status == "completed") is accepted
        if accepted:
            restored_store = ProjectStore(tmp_path)
            restored = restored_store.get(current.id)
            await StructuredTaskRunner(restored, client, restored_store).run(
                "mapping",
                "Map",
                {"criteria": [], "requirements": [{"id": "r"}]},
                CriteriaMappingResponse,
            )
            assert client.calls == 1  # durable reuse under identical provider policy

    asyncio.run(scenario())


def test_output_maximum_does_not_bypass_schema_or_completeness(tmp_path):
    async def scenario():
        current, store, client = provider_project(), ProjectStore(tmp_path), UsageClient(events=0)
        runner = StructuredTaskRunner(current, client, store)
        for text in ('{"complete":', '{"complete":false,"rows":[]}'):
            client.text = text
            with pytest.raises(TaskValidationError):
                await runner.run(
                    "mapping", "Map", {"criteria": [], "case": text}, CriteriaMappingResponse
                )
        assert all(job.result is None for job in current.analysis.jobs.values())

    asyncio.run(scenario())


@pytest.mark.parametrize("missing_output", [False, True])
def test_engine_resolves_both_models_and_archives_old_output_setting(
    tmp_path, monkeypatch, missing_output
):
    async def scenario():
        current = create_demo()
        current.run = Run(
            status="paused",
            mode="copilot",
            model="fixture",
            requested_output_tokens=16000,
            output_tokens=16000,
            context_tokens=328000,
            job_input_tokens=200000,
        )
        store = ProjectStore(tmp_path)
        store.save(current)
        models = [
            model_fixture(
                capabilities={
                    "limits": {
                        "max_context_window_tokens": 328000,
                        "max_output_tokens": None if missing_output else 128000,
                    }
                },
                billing=None,
            ),
            model_fixture(
                id="mapping-fixture",
                capabilities={
                    "limits": {"max_context_window_tokens": 200000, "max_output_tokens": 64000}
                },
                billing=None,
            ),
        ]
        client = CatalogueClient(models)
        monkeypatch.setattr("app.engine.new_client", lambda: client)
        prepared = []

        async def pause(project, *_):
            prepared.append(project.id)
            assert project.run.output_tokens == 128000
            assert project.run.mapping_output_tokens == 64000
            assert project.run.job_input_tokens == 200_000
            assert project.run.requested_input_tokens == 250_000
            assert (
                project.run.mapping_input_tokens == 200_000 - project.run.context_reserve_tokens - 1
            )
            mapping = StructuredTaskRunner(project, object(), store, role="mapping")
            assert mapping.budget.output_policy == PROVIDER_OUTPUT_POLICY
            project.run.status = "paused"
            return False

        monkeypatch.setattr("app.engine.prepare_documents", pause)
        engine = Engine(store)
        engine.start(
            current,
            StartRequest(
                mode="copilot",
                model="fixture",
                consent=True,
                reasoning_effort="medium",
                mapping_model="mapping-fixture",
                budget_strategy="utf8-bound",
                job_input_tokens=250_000,
            ),
        )
        await engine.tasks[current.id]
        assert current.revision == 2
        assert current.run.model == "fixture" and current.run.reasoning_effort == "medium"
        assert current.run.requested_output_tokens is None
        assert client.stopped
        if missing_output:
            assert not prepared and current.run.status == "failed"
            assert "Ausgabegrenze" in current.run.error and current.run.output_tokens is None
        else:
            assert prepared and current.run.status == "paused", current.run.error
            restored = ProjectStore(tmp_path).get(current.id)
            assert (
                restored.run.output_tokens == 128000 and restored.run.mapping_output_tokens == 64000
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("finish, failed", [("stop", False), ("length", True)])
def test_chat_accepts_large_complete_answer_but_rejects_provider_truncation(finish, failed):
    async def scenario():
        captured = {}
        answer = "Erklärung. " * 5000  # exceeds both former token-byte and character ceilings

        class Client:
            async def create_session(self, **options):
                captured.update(options)

                class Session:
                    async def send_and_wait(self, prompt, **_):
                        assert json.loads(prompt)["max_output_tokens"] == 128000
                        options["on_event"](
                            SimpleNamespace(
                                type="assistant.usage",
                                data=SimpleNamespace(
                                    output_tokens=42000,
                                    reasoning_tokens=2000,
                                    finish_reason=finish,
                                ),
                            )
                        )
                        return SimpleNamespace(
                            data=SimpleNamespace(
                                content=json.dumps(
                                    {
                                        "complete": True,
                                        "answer": answer,
                                        "citations": [],
                                    }
                                )
                            )
                        )

                    async def abort(self):
                        pass

                    async def disconnect(self):
                        pass

                return Session()

        result = generate_answer(
            Client(),
            AnalysisContext(create_demo()),
            {
                "question": "Erkläre den Ablauf",
                "model": "gpt-5.6-luna",
                "reasoning_effort": "medium",
                "context_tier": "default",
            },
            [],
            LIMITS,
        )
        if failed:
            with pytest.raises(ChatError, match="unvollständig"):
                await result
        else:
            response, citations = await result
            assert response.answer == answer and citations == []
        assert captured["model"] == "gpt-5.6-luna" and captured["reasoning_effort"] == "medium"

    asyncio.run(scenario())
