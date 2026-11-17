import pytest

from scripts.evaluate_mapping import score_predictions


def test_mapping_metrics_penalize_false_and_missing_links():
    cases = [{"id": "a", "expected": ["c1", "c2"]}, {"id": "b", "expected": []}]
    result = score_predictions(cases, {"a": ["c1", "c3"], "b": []})
    assert result["precision"] == result["recall"] == 0.5
    assert result["exact_set_match"] == 0.5
    assert result["false_mappings"] == result["missed_mappings"] == 1


def test_mapping_metrics_cannot_ignore_missing_cases():
    with pytest.raises(ValueError):
        score_predictions([{"id": "a", "expected": []}], {})


def test_provider_failure_is_not_counted_as_a_correct_empty_mapping():
    result = score_predictions([{"id": "a", "expected": []}], {"a": []}, failed_ids=["a"])
    assert result["exact_set_match"] == result["valid_run_fraction"] == 0


def test_credit_estimate_uses_declared_batch_and_context_without_inventing_prices():
    from scripts.evaluate_mapping import add_credit_estimates

    receipt = {
        "models": [
            {
                "model": "a",
                "input_tokens": 1000,
                "output_tokens": 100,
                "context_tier": "long_context",
            },
            {"model": "missing"},
        ]
    }
    catalogue = {
        "available_models": [
            {
                "id": "a",
                "billing": {
                    "tokenPrices": {
                        "batchSize": 1000000,
                        "inputPrice": 10,
                        "outputPrice": 50,
                        "longContext": {"inputPrice": 20, "outputPrice": 100},
                    }
                },
            }
        ]
    }
    result = add_credit_estimates(receipt, catalogue)
    assert result["models"][0]["estimated_uncached_ai_credits"] == 0.03
    assert result["models"][1]["estimated_uncached_ai_credits"] is None
