"""Local packet estimates and provider-reported output limits."""

from typing import Literal

BudgetStrategy = Literal["calibrated-v2", "utf8-bound"]
DEFAULT_BUDGET_STRATEGY: BudgetStrategy = "calibrated-v2"
OUTPUT_BUDGET_POLICY = "observed-response-v1"
PROVIDER_OUTPUT_POLICY = "provider-maximum-v1"


def output_exceeds_budget(
    text,
    *,
    tokens,
    byte_limit,
    policy,
    strategy: BudgetStrategy = DEFAULT_BUDGET_STRATEGY,
    observed=None,
    incomplete=False,
):
    """Provider mode must not reject valid output on a tokenizer/byte heuristic.

    Exact final-response usage, when supplied, and provider truncation remain
    authoritative. Without final-response usage the size is unknown, not a
    synthetic measurement. Schema, completeness and sources are checked separately.
    Explicit application ceilings retain their original conservative checks.
    """
    if incomplete:
        return True
    if policy == PROVIDER_OUTPUT_POLICY:
        return type(observed) is int and observed > tokens
    measured = observed if type(observed) is int else estimate_tokens(text, strategy)
    return measured > tokens or len(text.encode("utf-8")) > byte_limit


def estimate_tokens(text: str, strategy: BudgetStrategy = DEFAULT_BUDGET_STRATEGY) -> int:
    if strategy == "calibrated-v2":
        return (len(text.encode("utf-8")) * 2 + 4) // 5
    if strategy == "utf8-bound":
        return len(text.encode("utf-8"))
    raise ValueError("Unbekannte Strategie für das Tokenbudget.")


class BudgetExceededError(ValueError):
    pass
