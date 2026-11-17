"""Conservative packet estimates, distinct from provider tokens and UTF-8 safety caps.

No arbitrary-input tokenizer is exposed by pinned Copilot SDK 1.0.13. calibrated-v1
charges one unit per TWO ASCII letters/digits (2x the common 4-char heuristic), one
per punctuation, whitespace pair, and every non-ASCII UTF-8 byte. This intentionally
overestimates ordinary technical prose. It is an estimate, never a provider guarantee.
utf8-bound remains available. No content is truncated to meet either budget.

calibrated-v2 charges one unit per 2.8 UTF-8 bytes. Across 153 single calls of two
live runs, providers reported at least 3.25 characters per token (median 4.1), while
calibrated-v1 assumed about 1.45: it overstated prompts 2.2 to 2.8 times and rejected
a 50-page offer that fits a 128k model. 2.8 bytes keeps about 18 % below the lowest
observed density. It is the default for new runs; calibrated-v1 stays selectable.
"""

import math
import re

PROVIDER_OUTPUT_POLICY = "provider-maximum-v1"


def output_exceeds_budget(
    text, *, tokens, byte_limit, policy, strategy, observed=None, incomplete=False
):
    """Provider mode must not reject valid output on a tokenizer/byte heuristic.

    Exact final-response usage, when supplied, and provider truncation remain
    authoritative. Without final-response usage the size is unknown, not a
    synthetic measurement. Schema, completeness and sources are checked separately.
    Explicit/legacy application ceilings retain their original conservative checks.
    """
    if incomplete:
        return True
    if policy == PROVIDER_OUTPUT_POLICY:
        return type(observed) is int and observed > tokens
    measured = observed if type(observed) is int else estimate_tokens(text, strategy)
    return measured > tokens or len(text.encode("utf-8")) > byte_limit


CALIBRATED_V2_BYTES_PER_TOKEN = 2.8


def estimate_tokens(text: str, strategy="calibrated-v1") -> int:
    if strategy == "utf8-bound":
        return len(text.encode("utf-8"))
    if strategy == "calibrated-v2":
        return math.ceil(len(text.encode("utf-8")) / CALIBRATED_V2_BYTES_PER_TOKEN)
    if strategy != "calibrated-v1":
        raise ValueError("Unbekannte Strategie für das Tokenbudget.")
    return sum(
        math.ceil(len(part) / 2)
        if part.isascii() and (part.isalnum() or part.isspace())
        else len(part.encode("utf-8"))
        for part in re.findall(r"[A-Za-z0-9]+|[ \t\r\n]+|[^A-Za-z0-9 \t\r\n]", text)
    )


class BudgetExceededError(ValueError):
    pass
