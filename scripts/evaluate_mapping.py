"""Evaluate the same reviewed mapping fixtures through configurable, isolated Copilot tasks.

Offline scoring accepts saved predictions. Live mode requires an explicit --live flag,
uses synthetic fixtures only by default, and records numerical usage without credentials.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.outbound.copilot.copilot_adapter import friendly_error, new_client, stop_client
from app.adapters.outbound.copilot.copilot_models import (
    available_models,
    model_limits,
    validate_options,
)
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.criterion_mapping import map_requirements
from app.application.analysis.retrieval import fingerprint
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.bootstrap import wire
from app.domain.evidence_models import AtomicRequirementRecord
from app.domain.models import Project, Run

DEFAULT_FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/mapping_evaluation.json"


def add_credit_estimates(receipt, catalogue):
    """Use runtime AI Credit prices; never substitute OpenAI API dollar pricing."""
    models = {m["id"]: m for m in catalogue["available_models"]}
    for result in receipt["models"]:
        billing = models.get(result["model"], {}).get("billing") or {}
        base = billing.get("tokenPrices") or {}
        prices = base.get("longContext") if result.get("context_tier") == "long_context" else base
        prices = prices or base
        batch = base.get("batchSize")
        needed = [
            result.get("input_tokens"),
            result.get("output_tokens"),
            prices.get("inputPrice"),
            prices.get("outputPrice"),
            batch,
        ]
        result["copilot_pricing"] = {"batch_size": batch, "prices": prices}
        result["estimated_uncached_ai_credits"] = (
            (needed[0] * needed[2] + needed[1] * needed[3]) / batch
            if all(isinstance(v, (int, float)) and v >= 0 for v in needed) and batch
            else None
        )
        result["credit_estimate_note"] = (
            "Observed usage at runtime catalogue prices without cache discounts or promotions; "
            "an estimate, not an invoice or an account entitlement check."
        )
    return receipt


def score_predictions(cases, predictions, failed_ids=()):
    expected_ids = {case["id"] for case in cases}
    if len(expected_ids) != len(cases) or set(predictions) != expected_ids:
        raise ValueError("Predictions must cover every unique fixture exactly once.")
    failed_ids = set(failed_ids)
    if not failed_ids <= expected_ids:
        raise ValueError("Failed evaluations must refer to known fixtures.")
    tp = fp = fn = exact = 0
    details = []
    for case in cases:
        expected, actual = set(case["expected"]), set(predictions[case["id"]])
        tp += len(expected & actual)
        fp += len(actual - expected)
        fn += len(expected - actual)
        exact += actual == expected and case["id"] not in failed_ids
        details.append(
            {
                "id": case["id"],
                "expected": sorted(expected),
                "predicted": sorted(actual),
                "false_mappings": sorted(actual - expected),
                "missed_mappings": sorted(expected - actual),
                "valid_run": case["id"] not in failed_ids,
            }
        )
    return {
        "precision": tp / (tp + fp) if tp + fp else 1.0,
        "recall": tp / (tp + fn) if tp + fn else 1.0,
        "exact_set_match": exact / len(cases) if cases else 1.0,
        "true_positive_links": tp,
        "false_mappings": fp,
        "missed_mappings": fn,
        "valid_run_fraction": (len(cases) - len(failed_ids)) / len(cases) if cases else 1.0,
        "cases": details,
        "zero_denominator_policy": "1 when no positive links exist in denominator",
    }


def load_local_environment(path):
    if not path:
        return
    # Deliberate allow-list, no execution, interpolation, shell or printed values.
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() in {
            "COPILOT_GITHUB_TOKEN",
            "COPILOT_CLI_PATH",
            "COPILOT_SKIP_CLI_DOWNLOAD",
        }:
            os.environ[key.strip()] = value.strip().strip('"').strip("'")


async def live_evaluation(args, fixtures):
    client = None
    receipt = {
        "fixture_fingerprint": fingerprint(fixtures),
        "models": [],
        "data_kind": "synthetic fixture text",
        "quality_scope": "Small regression set; not domain-expert supplier qualification.",
    }
    try:
        load_local_environment(args.env_file)
        client = new_client()
        await asyncio.wait_for(client.start(), 45)
        available = await asyncio.wait_for(available_models(client), 30)
        if args.list_models:
            receipt["available_models"] = [
                {
                    "id": m.id,
                    "efforts": getattr(m, "supported_reasoning_efforts", None),
                    "billing": m.billing.to_dict() if getattr(m, "billing", None) else None,
                }
                for m in available.values()
            ]
            return receipt
        for model in args.models:
            if model not in available:
                receipt["models"].append({"model": model, "status": "not_available"})
                continue
            options = {"reasoning_effort": args.effort, "context_tier": args.context}
            validate_options(available[model], options)
            limits = model_limits(available[model], args.context)
            context = limits["context_tokens"] or 32000
            output = min(4096, limits["max_output_tokens"] or 4096)
            input_limit = min(
                16000, context - output - 2048, (limits["max_prompt_tokens"] or context) - 1024
            )
            predictions, details, errors = {}, [], []
            with tempfile.TemporaryDirectory(prefix="mae-mapping-evaluation-") as directory:
                project = Project(
                    name="Synthetic mapping evaluation",
                    is_demo=False,
                    documents=[],
                    requirements=[],
                    suppliers=[],
                    run=Run(
                        model=model,
                        status="running",
                        context_tokens=context,
                        job_input_tokens=input_limit,
                        output_tokens=output,
                        **options,
                    ),
                )
                runner = StructuredTaskRunner(project, client, ProjectStore(Path(directory)))
                requirements = [
                    AtomicRequirementRecord(
                        id=case["id"],
                        title=case["id"],
                        text=case["text"],
                        evidence=[
                            {
                                "document_id": "synthetic",
                                "section_id": case["id"],
                                "quote": case["text"],
                            }
                        ],
                    )
                    for case in fixtures["cases"]
                ]
                started = time.perf_counter()
                failure_reason = "Zuordnung unvollständig."
                try:
                    records, valid_ids = await map_requirements(
                        runner, requirements, fixtures["criteria"], "synthetic-eval"
                    )
                except (ValueError, OSError) as error:
                    records, valid_ids = [], set()
                    failure_reason = friendly_error(error)
                latency = time.perf_counter() - started
                for requirement in requirements:
                    identifier = requirement.id
                    mapped = [r for r in records if r.requirement_id == identifier]
                    predictions[identifier] = [r.criterion_id for r in mapped if r.criterion_id]
                    details.append({"id": identifier, "mappings": [r.model_dump() for r in mapped]})
                    if identifier not in valid_ids:
                        errors.append({"id": identifier, "error": failure_reason})
                jobs = list(project.analysis.jobs.values())
                in_tokens = (
                    sum(j.input_tokens or 0 for j in jobs)
                    if any(j.input_tokens is not None for j in jobs)
                    else None
                )
                out_tokens = (
                    sum(j.output_tokens or 0 for j in jobs)
                    if any(j.output_tokens is not None for j in jobs)
                    else None
                )
                cost = (
                    (in_tokens * args.input_price + out_tokens * args.output_price) / 1_000_000
                    if in_tokens is not None
                    and out_tokens is not None
                    and args.input_price is not None
                    and args.output_price is not None
                    else None
                )
                receipt["models"].append(
                    {
                        "model": model,
                        **options,
                        **score_predictions(
                            fixtures["cases"], predictions, [e["id"] for e in errors]
                        ),
                        "validation_errors": errors,
                        "case_runs": details,
                        "input_tokens": in_tokens,
                        "output_tokens": out_tokens,
                        "input_budget_estimates": sum(j.input_tokens_bound for j in jobs),
                        "output_budget_estimates": sum(j.output_tokens_bound for j in jobs),
                        "latency_seconds": latency,
                        "job_usage": [
                            {
                                "id": j.id,
                                "task": j.kind,
                                "attempts": j.attempts,
                                "input_tokens": j.input_tokens,
                                "output_tokens": j.output_tokens,
                                "input_estimate": j.input_tokens_bound,
                                "output_estimate": j.output_tokens_bound,
                                "cache_read_tokens": j.cache_read_tokens,
                                "status": j.status,
                            }
                            for j in jobs
                        ],
                        "estimated_cost": cost,
                        "cost_currency": args.currency if cost is not None else None,
                        "cost_note": "Only computed with observed usage and explicitly supplied per-million prices; not Copilot invoice reconciliation.",
                    }
                )
    except Exception as error:  # noqa: BLE001 — public receipt never contains raw provider errors
        receipt["connection_error"] = friendly_error(error)
    finally:
        if client:
            await stop_client(client)
    return receipt


def main():
    wire()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--predictions", type=Path)
    parser.add_argument("--usage-receipt", type=Path)
    parser.add_argument("--pricing-catalogue", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--models", nargs="+", default=[])
    parser.add_argument("--effort", default=None)
    parser.add_argument("--context", choices=["default", "long_context"], default="default")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--input-price", type=float)
    parser.add_argument("--output-price", type=float)
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    fixtures = json.loads(args.fixtures.read_text(encoding="utf-8"))
    if args.usage_receipt and args.pricing_catalogue:
        result = add_credit_estimates(
            json.loads(args.usage_receipt.read_text(encoding="utf-8")),
            json.loads(args.pricing_catalogue.read_text(encoding="utf-8")),
        )
    elif args.live:
        result = asyncio.run(live_evaluation(args, fixtures))
    elif args.predictions:
        result = score_predictions(
            fixtures["cases"], json.loads(args.predictions.read_text(encoding="utf-8"))
        )
    else:
        parser.error("Choose --live or --predictions; live inference is never implicit.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
