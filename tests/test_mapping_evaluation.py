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


def test_evaluation_scores_batched_cases_and_continues_after_model_failure(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from scripts import evaluate_mapping as evaluation

    calls = []

    class Model:
        async def start(self):
            pass

        async def stop(self):
            pass

        async def run_structured_task(self, kind, payload, schema, model):
            calls.append((model, len(payload["requirements"])))
            if model == "unavailable":
                raise ValueError("401 unauthorized")
            return {
                "complete": True,
                "rows": [
                    {"id": item["id"], "matches": [], "unmapped_reason": "Unrelated."}
                    for item in payload["requirements"]
                ],
            }

    async def models(_):
        return {name: SimpleNamespace(id=name, name=name) for name in ("unavailable", "available")}

    monkeypatch.setattr(evaluation.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(evaluation, "new_client", Model)
    monkeypatch.setattr(evaluation, "available_models", models)
    args = SimpleNamespace(
        models=["unavailable", "available"],
        env_file=None,
        list_models=False,
        context="default",
        effort=None,
        input_price=None,
        output_price=None,
        currency=None,
    )
    fixtures = {
        "cases": [{"id": str(i), "text": "Example", "expected": []} for i in range(16)],
        "criteria": [{"id": "c", "title": "Other"}],
    }
    receipt = asyncio.run(evaluation.live_evaluation(args, fixtures))
    assert "connection_error" not in receipt
    failed, passed = receipt["models"]
    assert failed["valid_run_fraction"] == 0 and len(failed["validation_errors"]) == 16
    assert passed["exact_set_match"] == passed["valid_run_fraction"] == 1
    assert sorted(size for model, size in calls if model == "available") == [1, 15]
    assert len(passed["case_runs"]) == 16 and len(passed["job_usage"]) == 2
