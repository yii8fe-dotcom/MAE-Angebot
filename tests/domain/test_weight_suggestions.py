import math

import pytest

from app.domain.weight_suggestions import suggested_weights


def test_higher_importance_takes_share_from_the_others_and_the_sum_stays():
    weights = dict.fromkeys("abcde", 0.2)
    result = suggested_weights(
        weights, {"a": "higher", "b": "same", "c": "same", "d": "lower", "e": "same"}
    )
    assert math.isclose(sum(result.values()), 1, abs_tol=1e-12)
    assert result["a"] > 0.2 > result["d"]
    assert result["b"] == result["c"] == result["e"]


def test_a_part_of_a_group_keeps_exactly_its_previous_sum():
    weights = {"a": 1 / 3, "b": 1 / 7}
    result = suggested_weights(weights, {"a": "lower", "b": "much_higher"})
    assert math.isclose(sum(result.values()), sum(weights.values()), abs_tol=1e-12)


@pytest.mark.parametrize("level", ["same", "much_higher", "lower"])
def test_equal_importance_changes_nothing(level):
    weights = {"a": 1 / 3, "b": 2 / 3}
    assert suggested_weights(weights, dict.fromkeys(weights, level)) == weights


def test_a_tiny_share_never_disappears():
    result = suggested_weights({"a": 0.0004, "b": 0.9996}, {"a": "much_lower", "b": "same"})
    assert 0 < result["a"] < 0.0004
