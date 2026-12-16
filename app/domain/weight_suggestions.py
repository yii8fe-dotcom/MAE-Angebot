"""Weights derived from how much a criterion matters, computed here and never by the model."""

from collections.abc import Mapping
from typing import Literal

Importance = Literal["much_lower", "lower", "same", "higher", "much_higher"]

IMPORTANCE_FACTORS: dict[Importance, float] = {
    "much_lower": 1 / 2,
    "lower": 2 / 3,
    "same": 1,
    "higher": 3 / 2,
    "much_higher": 2,
}


def suggested_weights(
    weights: Mapping[str, float], importance: Mapping[str, Importance]
) -> dict[str, float]:
    """Shares for the judged criteria of one group; together they keep their previous sum.

    Shares are rounded to 0.1 percentage points. The largest one takes the rounding
    difference, so weights of the other criteria and the 100 % of the group stay exact.
    """
    if len(set(importance.values())) < 2:
        return dict(weights)
    raw = {key: value * IMPORTANCE_FACTORS[importance[key]] for key, value in weights.items()}
    total, scale = sum(weights.values()), sum(raw.values())
    shares = {key: value * total / scale for key, value in raw.items()}
    result = {key: round(value, 3) or value for key, value in shares.items()}
    largest = max(result, key=result.__getitem__)
    result[largest] = total - sum(value for key, value in result.items() if key != largest)
    return result
