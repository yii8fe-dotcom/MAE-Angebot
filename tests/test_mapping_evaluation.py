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


def test_single_and_batch_modes_are_scored_on_the_same_reviewed_fixtures(tmp_path):
    """The harness maps the reviewed fixtures both ways and compares the criterion sets.

    The stand-in model answers from the expected labels, so both modes must agree and
    score perfectly; a live run then shows how far a real model's batches deviate.
    """
    import asyncio
    import json
    from pathlib import Path

    from test_evidence_pipeline import fixture_project

    from app.store import ProjectStore
    from app.structured_tasks import StructuredTaskRunner
    from scripts.evaluate_mapping import mode_agreement, predict

    fixtures = json.loads(
        (Path(__file__).parent / "fixtures/mapping_evaluation.json").read_text(encoding="utf-8")
    )
    expected = {c["id"]: c["expected"] for c in fixtures["cases"]}

    def entry(identifier):
        labels = expected[identifier]
        return {
            "matches": [{"criterion_id": c, "rationale": "Definition passt."} for c in labels],
            "unmapped_reason": "" if labels else "Kein Kriterium passt.",
        }

    class Oracle:
        def __init__(self):
            self.calls = []

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls.append(kind)
            if kind == "mapping_batch":
                return {
                    "complete": True,
                    "requirements": [
                        {"requirement_id": r["id"], **entry(r["id"])}
                        for r in payload["requirements"]
                    ],
                }
            return {"complete": True, **entry(payload["requirement"]["id"])}

    results = {}
    for mode in ("single", "batch"):
        client = Oracle()
        runner = StructuredTaskRunner(fixture_project(), client, ProjectStore(tmp_path / mode))
        predictions, _, errors = asyncio.run(
            predict(runner, fixtures["cases"], fixtures["criteria"], mode)
        )
        assert not errors
        assert score_predictions(fixtures["cases"], predictions)["exact_set_match"] == 1.0
        results[mode] = (predictions, client.calls)
    assert len(results["single"][1]) == len(fixtures["cases"])
    assert results["batch"][1] == ["mapping_batch"]
    agreement = mode_agreement(results["single"][0], results["batch"][0])
    assert agreement == {"identical_sets": 1.0, "differences": []}
