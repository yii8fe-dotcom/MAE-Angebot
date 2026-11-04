"""Reproducible offline pipeline measurements; synthetic model replies, never model quality."""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import evidence_pipeline as pipeline
from app.evidence_models import AtomicRequirementRecord
from app.models import Document, Project, Run, Section, Supplier
from app.retrieval import document_fragments
from app.store import ProjectStore
from app.structured_tasks import StructuredTaskRunner


class MeasuredStore(ProjectStore):
    def __init__(self, directory):
        self.writes = 0
        self.write_seconds = 0.0
        super().__init__(directory)

    def save(self, project):
        start = time.perf_counter()
        super().save(project)
        self.writes += 1
        self.write_seconds += time.perf_counter() - start


class MemoryStore:
    def __init__(self):
        self.writes = 0

    def save(self, _):
        self.writes += 1


def fixture(count=6, criteria_count=40, suppliers=2):
    # Build through public Pydantic models; no copies of pipeline implementation.
    from app.matrix_models import Criterion, MatrixConfiguration, MatrixTemplate, WeightScenario

    criteria = [
        Criterion(
            id=f"criterion-{i}",
            profile_id="fixture",
            position=str(i),
            group_id=("quality", "performance", "service", "supplier")[i % 4],
            title=f"Eigenschaft {i}",
            explanation=f"Prüfbares Merkmal {i}, mit Sollwert und Geltung.",
        )
        for i in range(criteria_count)
    ]
    weights = WeightScenario(
        id="weights",
        main=dict.fromkeys(("quality", "performance", "service", "supplier"), 0.25),
        sub={c.id: 1 / sum(x.group_id == c.group_id for x in criteria) for c in criteria},
    )
    template = MatrixTemplate(
        id="synthetic",
        filename="synthetic.json",
        sha256="synthetic",
        profiles=[],
        selected_profile_id="fixture",
        current_criteria=criteria,
        initial_weights=weights,
        mandatory=[],
    )
    reference = Document(
        id="reference",
        name="synthetic-reference.txt",
        kind="reference",
        sha256="reference-v1",
        size=0,
        sections=[
            Section(
                id=f"r{i}",
                label=f"Reference {i}",
                text=f"Eigenschaft {i}: Die Anlage soll mindestens {i + 10} Einheiten liefern.",
            )
            for i in range(count)
        ],
    )
    offers = [
        Document(
            id=f"offer-{s}",
            name=f"synthetic-offer-{s}.txt",
            kind="offer",
            sha256=f"offer-{s}-v1",
            size=0,
            sections=[
                Section(
                    id=f"p{i}",
                    label=f"Page {i}",
                    text=(
                        f"Die Anlage unterstützt Eigenschaft {i} mit 100 Einheiten im Dauerbetrieb. "
                        + "Weitere technische Angaben mit vollständig erhaltenem Geltungsbereich. "
                        * 20
                    ),
                )
                for i in range(3)
            ],
        )
        for s in range(suppliers)
    ]
    return Project(
        id="synthetic-benchmark",
        name="Synthetic benchmark",
        is_demo=False,
        documents=[reference, *offers],
        requirements=[],
        suppliers=[
            Supplier(id=f"supplier-{s}", name=f"Synthetic {s}", document_id=d.id)
            for s, d in enumerate(offers)
        ],
        matrix=MatrixConfiguration(
            template=template,
            profile_id="fixture",
            criteria=criteria,
            scenarios=[weights],
            active_scenario_id=weights.id,
        ),
        run=Run(id="synthetic-run", model="synthetic-fixture", status="running"),
    )


class FixtureModel:
    """Explicit deterministic test double. Does not evaluate language or supplier quality."""

    def __init__(self, latency=0):
        self.calls = Counter()
        self.latency = latency
        self.active = self.maximum_active = 0

    async def run_structured_task(self, kind, payload, schema, model):
        self.calls[kind] += 1
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        try:
            if self.latency:
                await asyncio.sleep(self.latency)
            return self.response(kind, payload, schema)
        finally:
            self.active -= 1

    def response(self, kind, payload, schema):
        if kind == "requirement_conditions":
            return {"complete": True, "segments": [payload["requirement"]["text"]]}
        if kind == "positive_safety":
            return {
                "complete": True,
                "reviewed_fragment_ids": [f["id"] for f in payload["source_fragments"]],
                "concerns": [],
            }
        if kind == "mapping":
            ids = [c["id"] for c in payload["criteria"] if c["id"] == "criterion-0"]
            if "matches" in schema.get("properties", {}):
                return {
                    "complete": True,
                    "matches": [
                        {"criterion_id": i, "rationale": "Synthetic fixture match."} for i in ids
                    ],
                    "unmapped_reason": "" if ids else "Synthetic fixture has no match.",
                }
            return {"complete": True, "criterion_ids": ids, "rationale": "Synthetic fixture match."}
        fragments = payload.get("source_fragments", [])
        fragment = fragments[-1] if fragments else None
        citation = (
            {
                "document_id": fragment["document_id"],
                "section_id": fragment["section_id"],
                "quote": fragment["text"][:200],
            }
            if fragment
            else None
        )
        if kind == "reference":
            return {
                "complete": True,
                "context_scope": "local",
                "requirements": [
                    {
                        "title": fragment["label"],
                        "text": fragment["text"],
                        "priority": "Soll",
                        "evidence": [citation],
                    }
                ],
            }
        if kind == "reference_context":
            return {"complete": True, "evidence": [citation]}
        if kind in ("offer_index", "claim_extraction"):
            return {
                "complete": True,
                "claims": [{"text": fragment["text"][:200], "evidence": [citation]}],
            }
        if kind == "claim_routing":
            return {
                "complete": True,
                "routes": [
                    {
                        "claim_id": c["id"],
                        "requirement_ids": [r["id"] for r in payload["requirements"]],
                        "rationale": "Synthetic fixture routing.",
                    }
                    for c in payload["claims"]
                ],
            }
        if kind == "comparison":
            packet = {
                "complete": True,
                "status": "fulfilled",
                "rationale": "Synthetic source assertion.",
                "evidence": [citation],
            }
            if "condition_results" in schema.get("properties", {}):
                return {
                    "complete": True,
                    "requirement_id": payload["requirement"]["id"],
                    "condition_results": [
                        {**packet, "condition_id": c["id"]}
                        for c in payload["requirement"]["condition_specs"]
                    ],
                }
            return packet
        raise AssertionError(f"Unsupported synthetic task: {kind}")


def measurements(project, model, store, elapsed):
    jobs = list(project.analysis.jobs.values())
    return {
        "pdf_pages": sum(d.page_count for d in project.documents),
        "reference_fragments": len(
            {c.fragment_id for c in project.analysis.coverage.values() if c.phase == "reference"}
        ),
        "offer_fragments": len(
            {c.fragment_id for c in project.analysis.coverage.values() if c.phase == "offer"}
        ),
        "atomic_requirements": len(project.analysis.requirements),
        "active_criteria": sum(c.active for c in project.matrix.criteria),
        "extracted_claims": len(project.analysis.claims),
        "jobs_by_task": dict(Counter(j.kind for j in jobs)),
        "calls_by_task": dict(model.calls),
        "input_budget_counts": sum(j.input_tokens_bound for j in jobs),
        "output_budget_counts": sum(j.output_tokens_bound for j in jobs),
        "stored_prompt_utf8_bytes": sum(len(j.prompt.encode()) for j in jobs),
        "retries": sum(max(j.attempts - 1, 0) for j in jobs),
        "failed_jobs": sum(j.status == "failed" for j in jobs),
        "runtime_seconds": elapsed,
        "sqlite_save_count": store.writes,
        "sqlite_save_seconds": getattr(store, "write_seconds", None),
        "maximum_model_concurrency": model.maximum_active,
        "provider_errors": 0,
        "budget_strategy": project.run.budget_strategy,
        "provider_input_tokens": None,
        "provider_output_tokens": None,
        "cache_hits": project.analysis.metrics.get("job_cache_hits", 0),
        "stage_cache_hits": project.analysis.metrics.get("stage_cache_hits", 0),
        "targeted_pairs": project.analysis.metrics.get("targeted_pairs", 0),
        "full_fallbacks": project.analysis.metrics.get("full_fallbacks", 0),
    }


async def benchmark(args):
    project = fixture()
    project.run.text_concurrency = args.concurrency
    project.run.budget_strategy = args.budget_strategy
    stages = {}
    originals = {}
    for name in ("_reference_pass", "_map_requirements", "_offer_pass", "_comparison_pass"):
        if not hasattr(pipeline, name):
            continue
        original = originals[name] = getattr(pipeline, name)

        async def timed(*a, fn=original, label=name, **kw):
            start = time.perf_counter()
            try:
                return await fn(*a, **kw)
            finally:
                stages[label] = stages.get(label, 0) + time.perf_counter() - start

        setattr(pipeline, name, timed)
    try:
        with tempfile.TemporaryDirectory(prefix="mae-benchmark-") as directory:
            store = MeasuredStore(Path(directory))
            model = FixtureModel(args.latency)
            started = time.perf_counter()
            await pipeline.run_evidence_pipeline(project, model, store)
            cold = measurements(project, model, store, time.perf_counter() - started)
            cold["stage_seconds"] = dict(stages)
            cold["durable_stage_seconds"] = {
                k: v.runtime_seconds for k, v in project.analysis.stages.items()
            }
            before_calls, before_writes = sum(model.calls.values()), store.writes
            started = time.perf_counter()
            await pipeline.run_evidence_pipeline(project, model, store)
            warm = {
                "runtime_seconds": time.perf_counter() - started,
                "additional_calls": sum(model.calls.values()) - before_calls,
                "additional_saves": store.writes - before_writes,
            }
            view_start = time.perf_counter()
            from app.project_view import project_view

            for _ in range(100):
                view = json.dumps(project_view(project, True), ensure_ascii=False)
            polling = {
                "mean_summary_seconds": (time.perf_counter() - view_start) / 100,
                "summary_bytes": len(view.encode()),
                "requests_per_minute": 60 / 0.65,
            }
            from app.project_view import progress_view

            polling["progress_bytes"] = len(json.dumps(progress_view(project)).encode())
        mapping_project = fixture(count=100, suppliers=1)
        mapping_project.analysis.requirements = [
            AtomicRequirementRecord(
                id=f"ref-{i}",
                title=s.label,
                text=s.text,
                evidence=[{"document_id": "reference", "section_id": s.id, "quote": s.text}],
            )
            for i, s in enumerate(mapping_project.documents[0].sections)
        ]
        memory, mapping_model = MemoryStore(), FixtureModel()
        started = time.perf_counter()
        await pipeline._map_requirements(
            mapping_project, StructuredTaskRunner(mapping_project, mapping_model, memory)
        )
        mapping = measurements(
            mapping_project, mapping_model, memory, time.perf_counter() - started
        )
        mapping["sqlite_save_count"] = None
        mapping["memory_save_count"] = memory.writes
        text = project.documents[1].sections[0].text * 50
        sample = project.documents[1].model_copy(deep=True)
        sample.sections = [Section(id="large", label="Synthetic large text", text=text)]
        sizes = {str(n): len(document_fragments(sample, n)) for n in (1024, 2048, 4096, 8192)}
        return {
            "label": args.label,
            "model_kind": "deterministic offline test double",
            "latency_per_call_seconds": args.latency,
            "cold": cold,
            "warm": warm,
            "mapping_100x40": mapping,
            "polling": polling,
            "fragment_sizing": {
                "source_utf8_bytes": len(text.encode()),
                "counts_by_byte_cap": sizes,
            },
            "limitations": "Synthetic scheduler/SQLite/input-volume measurements. No live model quality, token billing or supplier-document benchmark.",
        }
    finally:
        for name, original in originals.items():
            setattr(pipeline, name, original)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="working-tree")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--latency", type=float, default=0)
    parser.add_argument("--concurrency", type=int, choices=[1, 2, 3, 4], default=1)
    parser.add_argument(
        "--budget-strategy", choices=["utf8-bound", "calibrated-v1"], default="calibrated-v1"
    )
    args = parser.parse_args()
    result = asyncio.run(benchmark(args))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
