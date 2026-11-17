import pytest
from test_evidence_pipeline import fixture_project

from app.budgeting import PROVIDER_OUTPUT_POLICY, estimate_tokens
from app.copilot_models import resolve_budgets
from app.models import Run
from app.retrieval import assert_complete_coverage, document_fragments
from app.structured_tasks import TaskBudget


@pytest.mark.parametrize(
    "text",
    [
        "German technical values 30 units/hour. " * 100,
        "温度😀ÄΩ" * 500,
        "x" * 10000,
        '{"table": [1,2,3,4]}' * 100,
    ],
)
def test_estimate_is_not_byte_bound_and_unicode_coverage_is_exact(text):
    estimate = estimate_tokens(text)
    byte_count = len(text.encode())
    assert byte_count / 2 <= estimate <= byte_count
    project = fixture_project()
    document = project.documents[0]
    document.sections[0].text = text
    fragments = document_fragments(document, 1024)
    assert_complete_coverage(fragments, [document])
    for f in fragments:
        assert f.text == text[f.start : f.end]


def test_budget_units_and_strict_fallback_are_explicit():
    budgets = resolve_budgets({"context_tokens": 328000, "max_output_tokens": 128000})
    calibrated = TaskBudget.from_run(Run(**budgets))
    strict = TaskBudget.from_run(Run(**budgets, budget_strategy="utf8-bound"))
    assert calibrated.input_byte_limit == calibrated.input_tokens * 4
    assert strict.input_byte_limit == strict.input_tokens
    assert calibrated.output_tokens == strict.output_tokens == 128000
    assert calibrated.output_byte_limit is strict.output_byte_limit is None
    assert calibrated.output_policy == strict.output_policy == PROVIDER_OUTPUT_POLICY


def test_unresolved_provider_budgets_cannot_start_a_task():
    with pytest.raises(ValueError, match="bestätigte positive"):
        TaskBudget.from_run(Run())


@pytest.mark.parametrize(
    "limits,requested,reserve,input_ceiling",
    [
        # Provider maximum: up to 32k of the answer maximum stays free below the input.
        ({"context_tokens": 200000, "max_output_tokens": 32000}, None, 32000, 159807),
        ({"context_tokens": 328000, "max_output_tokens": 128000}, None, 32768, 250000),
        ({"context_tokens": 64000, "max_output_tokens": 8192}, None, 8192, 47615),
        # An explicit output budget is reserved in full.
        ({"context_tokens": 200000, "max_output_tokens": 64000}, 48000, 48000, 143807),
    ],
)
def test_input_ceiling_keeps_an_explicit_answer_reserve(limits, requested, reserve, input_ceiling):
    budgets = resolve_budgets(limits, requested_output=requested)
    assert budgets["output_reserve_tokens"] == reserve
    assert budgets["job_input_tokens"] == input_ceiling
    budget = TaskBudget.from_run(Run(**budgets))
    # Every call within the input ceiling can still request the whole reserve.
    assert budget.session_output_limit >= reserve


def test_answer_limit_reaches_the_provider_session():
    import asyncio

    from copilot import ModelCapabilitiesOverride

    from app.structured_tasks import isolated_json_call

    seen = {}

    class Session:
        async def send_and_wait(self, prompt, timeout):
            return type("Answer", (), {"data": type("Data", (), {"content": "{}"})()})()

        async def disconnect(self):
            pass

    class Client:
        async def create_session(self, **options):
            seen.update(options)
            return Session()

    asyncio.run(
        isolated_json_call(Client(), "m", "reference", {}, "{}", {}, max_output_tokens=12345)
    )
    capabilities = seen["model_capabilities"]
    assert isinstance(capabilities, ModelCapabilitiesOverride)
    assert capabilities.limits.max_output_tokens == 12345
    seen.clear()
    asyncio.run(isolated_json_call(Client(), "m", "reference", {}, "{}", {}))
    assert "model_capabilities" not in seen
