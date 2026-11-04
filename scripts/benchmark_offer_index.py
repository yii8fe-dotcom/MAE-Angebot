"""Measure requirement-batch duplication against current or an archived app package.

The same synthetic input, real SQLite and zero-latency model double are used for both.
--source-root selects a previously inspected git archive, never provider documents.
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path


async def measure(root):
    sys.path.insert(0, str(root))
    from app.evidence_pipeline import _offer_pass
    from app.models import Document, Project, Requirement, Run, Section
    from app.retrieval import document_fragments
    from app.store import ProjectStore
    from app.structured_tasks import StructuredTaskRunner

    class Store(ProjectStore):
        writes = 0

        def save(self, project):
            self.writes += 1
            return super().save(project)

    class Model:
        def __init__(self):
            self.calls = Counter()

        async def run_structured_task(self, kind, payload, *_):
            self.calls[kind] += 1
            if kind == "claim_routing":
                return {
                    "complete": True,
                    "routes": [
                        {
                            "claim_id": c["id"],
                            "requirement_ids": [r["id"] for r in payload["requirements"]],
                            "rationale": "All synthetic requirements apply.",
                        }
                        for c in payload["claims"]
                    ],
                }
            fragment = payload["source_fragments"][0]
            claim = {
                "text": fragment["text"],
                "evidence": [
                    {
                        "document_id": fragment["document_id"],
                        "section_id": fragment["section_id"],
                        "quote": fragment["text"],
                    }
                ],
            }
            if kind == "offer_index":
                claim.update(
                    requirement_ids=[r["id"] for r in payload["requirements"]],
                    applicability="direct",
                )
            else:
                claim.update(scope="local")
            return {"complete": True, "claims": [claim]}

    project = Project(
        name="Claim batching study",
        is_demo=False,
        suppliers=[],
        documents=[],
        requirements=[
            Requirement(
                id=f"r{i}",
                title=f"Condition {i}",
                source="synthetic",
                text=f"Requirement {i}. " + "Detailed technical condition with exact scope. " * 12,
            )
            for i in range(40)
        ],
        run=Run(model="fixture", status="running", budget_strategy="utf8-bound"),
    )
    document = Document(
        id="offer",
        name="synthetic.txt",
        kind="offer",
        sha256="fixture",
        size=800,
        sections=[
            Section(
                id="p1",
                label="Synthetic source",
                text="Complete original supplier statement. " * 20,
            )
        ],
    )
    project.documents = [document]
    fragments = document_fragments(document, 1024)
    with tempfile.TemporaryDirectory(prefix="mae-claim-study-") as directory:
        store, model = Store(Path(directory)), Model()
        runner = StructuredTaskRunner(project, model, store)
        started = time.perf_counter()
        await _offer_pass(project, runner, fragments)
        elapsed = time.perf_counter() - started
        result = {
            "requirements": len(project.requirements),
            "source_fragments": len(fragments),
            "calls": dict(model.calls),
            "source_extraction_calls": model.calls["offer_index"] + model.calls["claim_extraction"],
            "stored_claims": len(project.analysis.claims),
            "sqlite_saves": store.writes,
            "runtime_seconds": elapsed,
            "input_budget_counts": sum(
                j.input_tokens_bound for j in project.analysis.jobs.values()
            ),
            "prompt_utf8_bytes": sum(
                len(j.prompt.encode()) for j in project.analysis.jobs.values()
            ),
            "kind": "Synthetic zero-latency provider double; real SQLite; strict UTF-8 budget in both versions.",
        }
        before = model.calls.copy()
        before_writes = store.writes
        for requirement in project.requirements:
            requirement.text += " Revised operating scope."
        started = time.perf_counter()
        await _offer_pass(project, runner, fragments)
        delta = model.calls - before
        result["after_requirement_edit"] = {
            "additional_calls": dict(delta),
            "additional_source_extraction_calls": delta["offer_index"] + delta["claim_extraction"],
            "additional_saves": store.writes - before_writes,
            "runtime_seconds": time.perf_counter() - started,
        }
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(measure(args.source_root.resolve()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
