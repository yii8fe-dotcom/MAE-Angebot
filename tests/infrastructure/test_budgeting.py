import math

import pytest

from app.application.analysis.retrieval import assert_complete_coverage, document_fragments
from app.application.analysis.tasks.structured_tasks import TaskBudget
from app.domain.model_policy import resolve_budgets
from app.domain.models import Run, StartRequest
from app.infrastructure.budgeting import PROVIDER_OUTPUT_POLICY, estimate_tokens
from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project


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
    assert estimate == math.ceil(byte_count / 2.5)
    assert estimate_tokens(text, "utf8-bound") == byte_count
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
    assert calibrated.strategy == StartRequest(mode="copilot").budget_strategy == "calibrated-v2"
    assert calibrated.output_tokens == strict.output_tokens == 128000
    assert calibrated.output_byte_limit is strict.output_byte_limit is None
    assert calibrated.output_policy == strict.output_policy == PROVIDER_OUTPUT_POLICY


def test_retired_strategy_is_rejected_by_start_request_and_estimator():
    with pytest.raises(ValueError):
        StartRequest(mode="copilot", budget_strategy="calibrated-v1")
    with pytest.raises(ValueError, match="Unbekannte Strategie"):
        estimate_tokens("Angebot", "calibrated-v1")


def test_unresolved_provider_budgets_cannot_start_a_task():
    with pytest.raises(ValueError, match="bestätigte positive"):
        TaskBudget.from_run(Run())


@pytest.mark.parametrize(
    "requested, expected", [(None, 80_000), (35_000, 35_000), (950_000, 80_000)]
)
def test_input_budget_respects_provider_and_explicit_ceiling(requested, expected):
    request = StartRequest(mode="copilot", job_input_tokens=requested)
    resolved = resolve_budgets(
        {"context_tokens": 1_050_000, "max_prompt_tokens": 922000, "max_output_tokens": 128000},
        requested_input=request.job_input_tokens,
    )
    assert resolved["job_input_tokens"] == expected
