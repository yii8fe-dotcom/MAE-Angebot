"""The prompt of a structured model task: its budget, its schema and its stable job key.

TASK_VERSION, the schema text and job_key bind stored jobs; they change only on purpose."""

import json
import math
from dataclasses import dataclass, field, fields
from functools import cache

from app.application.analysis.prompts.prompt_registry import (
    SYSTEM,
    SYSTEM_POLICY_VERSION,
    prompt_version,
)
from app.application.analysis.retrieval import token_upper_bound
from app.domain.models import Run
from app.infrastructure.budgeting import (
    DEFAULT_BUDGET_STRATEGY,
    OUTPUT_BUDGET_POLICY,
    PROVIDER_OUTPUT_POLICY,
    BudgetExceededError,
    BudgetStrategy,
    capped_input_tokens,
    estimate_tokens,
    estimate_tokens_for_bytes,
)
from app.infrastructure.fingerprint import fingerprint

TASK_VERSION = "mea-structured-v2"


VALIDATION_RETRY = """\nThe previous response failed schema, ID or source validation. Address
each reported field and validation reason in _validation_retry.errors. Regenerate the complete
response using only the unchanged original data. Copy allowed requirement, condition and source
IDs exactly. Quotes must be verbatim substrings of the correct original source, including table
and Markdown characters. Do not fabricate quote repairs, missing facts or omitted checks.
Do not skip sources. Reference information alone cannot prove supplier fulfillment."""


@dataclass(frozen=True)
class TaskBudget:
    context_tokens: int
    input_tokens: int
    output_tokens: int
    overhead: int = 1024
    strategy: BudgetStrategy = DEFAULT_BUDGET_STRATEGY
    reserve: int = 8192
    output_policy: str = OUTPUT_BUDGET_POLICY
    # Carries the live usage feedback of the run; never part of a signature or comparison.
    run: Run | None = field(default=None, compare=False, repr=False)
    # The ~200 KB packet cap applies to tasks that split their sources into windows.
    # Tasks that must see a whole catalogue or offer use the model's full input limit;
    # their different input_tokens already distinguish their signatures.
    packet_cap: bool = field(default=True, compare=False)

    def __post_init__(self):
        if self.packet_cap:
            object.__setattr__(
                self, "input_tokens", capped_input_tokens(self.input_tokens, self.strategy)
            )

    @property
    def settings(self):
        return {f.name: getattr(self, f.name) for f in fields(self) if f.compare}

    @classmethod
    def from_run(cls, run, *, role="evaluation", full=False):
        """``role`` is "mapping" or "scoring" only when the run has an own model for it."""
        mapping, own_model = role == "mapping", role != "evaluation"
        names = (
            (role + "_context_tokens", role + "_input_tokens", role + "_output_tokens")
            if own_model
            else ("context_tokens", "job_input_tokens", "output_tokens")
        )
        values = [getattr(run, name, None) for name in names]
        if any(not isinstance(value, int) or value <= 0 for value in values):
            raise ValueError("Für die Analyse fehlen bestätigte positive Modell- und Jobbudgets.")
        output_policy = (
            PROVIDER_OUTPUT_POLICY
            if run.requested_output_tokens is None
            and (own_model or run.provider_output_tokens == values[2])
            else OUTPUT_BUDGET_POLICY
        )
        if full and not mapping:
            provider_input = (
                run.scoring_provider_input_tokens if own_model else run.provider_input_tokens
            )
            values[1] = full_input_tokens(run, values[1], values[0], provider_input)
        return cls(
            *values,
            strategy=run.budget_strategy,
            reserve=run.context_reserve_tokens,
            run=run,
            output_policy=output_policy,
            packet_cap=not (full and not mapping),
        )

    def input_estimate(self, prompt):
        return self.input_estimate_for_bytes(token_upper_bound(SYSTEM + prompt))

    def input_estimate_for_bytes(self, size):
        return estimate_tokens_for_bytes(size, self.strategy) + self.overhead

    def observe_input(self, estimate, reported):
        if self.run is not None and reported > estimate:
            self.run.input_token_factor = max(self.run.input_token_factor, reported / estimate)

    def adjusted_input(self, estimate):
        return math.ceil(estimate * (self.run.input_token_factor if self.run else 1))

    def check_estimate(self, estimate):
        bound = self.adjusted_input(estimate)
        if bound > self.input_tokens:
            raise BudgetExceededError(
                "Das Arbeitspaket überschreitet das Eingabebudget; keine Kürzung."
            )
        return bound

    def check_input(self, prompt):
        return self.check_estimate(self.input_estimate(prompt))

    def count(self, text):
        return estimate_tokens(text, self.strategy)

    def response_limit(self, prompt):
        return min(
            self.output_tokens, self.context_tokens - self.check_input(prompt) - self.reserve
        )

    @property
    def output_byte_limit(self):
        if self.output_policy == PROVIDER_OUTPUT_POLICY:
            return None
        return self.output_tokens * (1 if self.strategy == "utf8-bound" else 4)


@cache
def prompt_schema(response_model):
    def compact(node):
        if isinstance(node, list):
            return [compact(item) for item in node]
        if isinstance(node, dict):
            return {
                key: compact(value)
                for key, value in node.items()
                if key != "title" or not isinstance(value, str)
            }
        return node

    return compact(response_model.model_json_schema())


def job_key(kind, model, options, prompt, strategy, output_policy, reuse_scope=None):
    return fingerprint(
        [
            TASK_VERSION,
            model,
            options,
            SYSTEM,
            prompt_version(kind),
            SYSTEM_POLICY_VERSION,
            strategy,
            output_policy,
            prompt,
            *([reuse_scope] if reuse_scope is not None else []),
        ]
    )


def make_prompt(task: str, instruction: str, payload: dict, response_model, budget: TaskBudget):
    body = {
        "task": task,
        "instruction": instruction,
        "output_schema": prompt_schema(response_model),
        "source_data": payload,
        "max_output_tokens": budget.output_tokens,
    }
    if budget.output_byte_limit is not None:
        body["max_output_utf8_bytes"] = budget.output_byte_limit
    while True:
        prompt = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        available = budget.response_limit(prompt)
        if available <= 0:
            raise BudgetExceededError("Der vollständige Prompt lässt keinen Antwortkontext frei.")
        if body["max_output_tokens"] <= available:
            return prompt
        body["max_output_tokens"] = available
        if "max_output_utf8_bytes" in body:
            body["max_output_utf8_bytes"] = available * (
                1 if budget.strategy == "utf8-bound" else 4
            )


def full_input_tokens(run, job_input, context, provider_input):
    """The model's own input limit, as resolve_budgets computes it before the packet cap.

    A job budget below the cap (an explicit request or a small model) stays as it is.
    """
    if job_input < capped_input_tokens(job_input + 1, run.budget_strategy):
        return job_input
    maximum = min(context - run.context_reserve_tokens - 1, provider_input or context)
    if run.requested_input_tokens is not None:
        maximum = min(maximum, run.requested_input_tokens)
    return max(job_input, maximum)


# Tasks that need the whole catalogue or the whole offer in one call or session.
FULL_CONTEXT_KINDS = frozenset(
    {
        "requirement_deduplication",
        "comparison_batch",
        "comparison_batch_correction",
        "criterion_evidence",
        "criterion_part_evidence",
        "comparison_part",
        "comparison_part_correction",
        "comparison_part_resolution",
        "comparison_resolution",
        "offer_part_plan",
        "offer_element_subdivision",
        # One criterion across all suppliers, with every cited original section.
        # Diagnose 5 (v0.1.10): three criteria exceeded 200 KB and stayed unscored.
        "criterion_scoring",
    }
)
